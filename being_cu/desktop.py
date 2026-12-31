"""Screen and input adapter with thread-affine screen handles. The UI never owns device handles."""

from __future__ import annotations

import io
import math
import sys
import threading
import time

from PIL import Image

# Maximum encoded widths in pixels. The pointer and frame header keep the
# original monitor coordinates, independent of scaling and the active crop.
GAME_WIDTH = 576
FULL_WIDTH = 960
DETAIL_WIDTH = 1080
JPEG_QUALITY = 80
RESOLUTION_PROFILES = {
    "low": {"game": 480, "full": 768, "detail": 960, "quality": 72},
    "medium": {"game": GAME_WIDTH, "full": FULL_WIDTH, "detail": DETAIL_WIDTH, "quality": JPEG_QUALITY},
    "high": {"game": 768, "full": 1280, "detail": 1440, "quality": 85},
}

_POINTER = {"move", "click", "double_click", "right_click", "scroll", "drag"}
_KEYBOARD = {"hotkey", "key_down", "key_up", "key_hold"}
_REPEATABLE_MOVE_KEYS = {"left", "right", "up", "down", "w", "a", "s", "d", "shift"}
KEYBOARD_INPUT = (_KEYBOARD - {"key_up"}) | {"type"}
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
    "win": "cmd",
    "windows": "cmd",
    "super": "cmd",
    "meta": "cmd",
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
_WIN_SAFE_CHORDS = frozenset({
    frozenset({"cmd", "d"}),
    frozenset({"cmd", "m"}),
    frozenset({"cmd", "shift", "m"}),
    frozenset({"cmd", "down"}),
    frozenset({"cmd", "up"}),
    frozenset({"cmd", "left"}),
    frozenset({"cmd", "right"}),
    frozenset({"cmd", "tab"}),
    frozenset({"cmd", "e"}),
    frozenset({"cmd", "s"}),
    frozenset({"cmd", "i"}),
})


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


def scroll_step(value):
    """Accept wheel steps (-30..30) or pixel-scale deltas (-3000..3000) and map to bounded steps."""
    raw = _number(value, -3000, 3000)
    if -30 <= raw <= 30:
        return round(raw)
    sign = 1 if raw > 0 else -1
    if sys.platform == "darwin":
        # macOS pynput scrolls in lines (kCGScrollEventUnitLine), ~3x gentler than Windows wheel notches.
        return sign * max(12, min(30, round(abs(raw) / 25)))
    return sign * max(3, min(10, round(abs(raw) / 100)))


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


class _EscapeMonitor(threading.Thread):
    """Watch only Escape's current state, without a keyboard hook or layout lookup."""

    def __init__(self, pressed, callback):
        super().__init__(daemon=True, name="being-escape")
        self.pressed, self.callback = pressed, callback
        self.ready = threading.Event()
        self.finished = threading.Event()
        self.failure = None

    def run(self):
        down = False
        try:
            while not self.finished.is_set():
                current = self.pressed()
                if current and not down:
                    self.callback()
                down = current
                self.ready.set()
                self.finished.wait(0.008)
        except Exception as exc:
            self.failure = type(exc).__name__
        finally:
            self.ready.set()

    def wait(self):
        if not self.ready.wait(2):
            raise TimeoutError

    def stop(self):
        self.finished.set()


def install_escape(callback):
    """Only observe Escape. The listener does not swallow or store any keystrokes."""
    from pynput import keyboard

    def pressed(k):
        if k == keyboard.Key.esc:
            callback()

    if sys.platform == "darwin":
        from Quartz import CGEventSourceKeyState, kCGEventSourceStateCombinedSessionState

        esc = keyboard.Key.esc.value.vk
        listener = _EscapeMonitor(
            lambda: CGEventSourceKeyState(kCGEventSourceStateCombinedSessionState, esc), callback
        )
    else:
        listener = keyboard.Listener(on_press=pressed)
    listener.start()
    return listener


_KEY_LABELS = {
    "cmd": "⌘", "ctrl": "Ctrl", "alt": "⌥", "shift": "⇧",
    "enter": "↵", "space": "Space", "tab": "Tab", "esc": "Esc",
    "backspace": "⌫", "delete": "⌦",
    "left": "←", "right": "→", "up": "↑", "down": "↓",
    "home": "Home", "end": "End", "page_up": "PgUp", "page_down": "PgDn",
}


def _format_keys(keys):
    labels = {**_KEY_LABELS, "cmd": "Win"} if sys.platform == "win32" else _KEY_LABELS
    parts = [labels.get(k, k.upper() if len(k) == 1 else k) for k in keys]
    return " + ".join(parts)


class Desktop:
    """Serialize input and release together. Capture has its own worker."""

    def __init__(self, *, clock=time.monotonic):
        self._clock = clock
        self._screens = threading.local()
        self._screen = self._keyboard = self._mouse = None
        self._deadlines: dict[str, float] = {}
        self._key_epochs: dict[str, int] = {}
        self._focus_epoch = 0
        self._key_codes = {}
        self._buttons = {}
        self.blocked_rect = None
        self.blocked_point = None
        self.passive_rect = None
        self.other_rects = ()
        self.filtered_capture = None
        self.on_keys = None
        self.capture_excluded = False
        self.focused = False
        self.owns_keyboard = False
        self.cancelled = lambda: False
        self.resolution = "high"
        # MSS uses points on macOS, physical pixels on DPI-aware Windows processes.
        self.scale = 1.0

    @property
    def held_keys(self):
        return sorted(self._deadlines)

    @property
    def _screen(self):
        return getattr(self._screens, 'handle', self._shared_screen)

    @_screen.setter
    def _screen(self, handle):
        # Externally supplied screen providers may be shared. Native MSS is
        # always created and closed by its owning worker.
        self._shared_screen = handle

    def _monitor(self):
        if self._screen is None:
            import mss

            self._screens.handle = getattr(mss, "MSS", mss.mss)()
        monitors = self._screen.monitors[1:]
        if not monitors and hasattr(self._screens, "handle"):
            # mss caches self._monitors permanently on first call; drop a stale empty cache.
            self.close_screen()
            import mss

            self._screens.handle = getattr(mss, "MSS", mss.mss)()
            monitors = self._screen.monitors[1:]
        if not monitors and sys.platform == "darwin" and self._shared_screen is None:
            try:
                import Quartz

                rect = Quartz.CGDisplayBounds(Quartz.CGMainDisplayID())
                w, h = int(rect.size.width), int(rect.size.height)
                if w > 0 and h > 0:
                    return dict(left=int(rect.origin.x), top=int(rect.origin.y), width=w, height=h)
            except Exception:
                pass
        if not monitors:
            raise RuntimeError("没有可用的主显示器")
        return next((m for m in monitors if m.get("is_primary")), None) or next(
            (m for m in monitors if m["left"] == m["top"] == 0), monitors[0]
        )

    def _overlays(self, *, include_passive=False):
        scale = self.scale
        for rect in (self.blocked_rect, *self.other_rects, self.passive_rect if include_passive else None):
            if rect is not None:
                x, y, w, h = rect
                yield (
                    math.floor(x * scale),
                    math.floor(y * scale),
                    math.ceil((x + w) * scale),
                    math.ceil((y + h) * scale),
                )

    def _grab(self, region):
        if self.filtered_capture is not None:
            # Never retry a failed filtered capture with an unfiltered screen grab.
            return self.filtered_capture(region)
        before = tuple(self._overlays(include_passive=True))
        excluded = self.capture_excluded
        shot = self._screen.grab(region)
        image = Image.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX")
        if excluded and self.capture_excluded:
            return image
        # Older Windows versions and some layered windows cannot set display affinity.
        # Mask in source pixels, including any windows moved while the grab was running.
        x, y = region["left"], region["top"]
        sx, sy = image.width / region["width"], image.height / region["height"]
        for l, t, r, b in set(before).union(self._overlays(include_passive=True)):
            mask = (
                max(0, math.floor((l - x) * sx)),
                max(0, math.floor((t - y) * sy)),
                min(image.width, math.ceil((r - x) * sx)),
                min(image.height, math.ceil((b - y) * sy)),
            )
            if mask[2] > mask[0] and mask[3] > mask[1]:
                image.paste((32, 34, 40), mask)
        return image

    def resolve_capture(self, max_width: int = FULL_WIDTH) -> tuple[int, int]:
        """Resolve requested width and JPEG quality using the active resolution tier."""
        requested = int(_number(max_width, 1, 4096))
        tier = self.resolution if self.resolution in RESOLUTION_PROFILES else "high"
        profile = RESOLUTION_PROFILES[tier]
        if tier == "medium":
            return requested, profile["quality"]
        mapped = {GAME_WIDTH: profile["game"], FULL_WIDTH: profile["full"], DETAIL_WIDTH: profile["detail"]}
        if requested in mapped:
            return mapped[requested], profile["quality"]
        scaled = max(1, min(4096, round(requested * profile["full"] / FULL_WIDTH)))
        return scaled, profile["quality"]

    def capture(self, max_width: int = FULL_WIDTH, crop: tuple | None = None) -> tuple[bytes, int, int]:
        """Return JPEG and the uncropped monitor size in the pointer's coordinate system."""
        width, quality = self.resolve_capture(max_width)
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
        image = self._grab(region)
        if image.width > width:
            image = image.resize(
                (width, max(1, round(image.height * width / image.width))),
                Image.Resampling.BILINEAR,
                reducing_gap=2.0,
            )
        data = io.BytesIO()
        image.save(data, "JPEG", quality=quality)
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
        if any(l <= point[0] < r and t <= point[1] < b for l, t, r, b in self._overlays()):
            self.blocked_point = tuple(math.floor(v / self.scale) for v in point)
            raise Rejected("overlay_blocked")

    def _check_running(self):
        if self.cancelled():
            self.release()
            raise Rejected("cancelled")
        if self.focused:
            self.release()
            raise Rejected("overlay_focused")

    def _check_keyboard(self):
        self._check_running()
        if self.owns_keyboard:
            self.release()
            raise Rejected("target_not_focused")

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
            dx = scroll_step(action.get("delta_x", 0))
            dy = scroll_step(action.get("delta_y", 0 if dx else -5))
        if self._mouse is None:
            from pynput import mouse

            if sys.platform == "darwin":
                class _MacMouse(mouse.Controller):
                    def click(self, button, count=1):
                        with self as controller:
                            for idx in range(count):
                                controller.press(button)
                                time.sleep(0.025)
                                controller.release(button)
                                if idx + 1 < count:
                                    time.sleep(0.04)

                self._mouse = _MacMouse()
            else:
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
            # Wait briefly for scroll animation / compositor flush so next frame reflects real movement.
            time.sleep(0.15)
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
        elif kind == "double_click":
            self._mouse.click(self._buttons["left"], 2)
            self._focus_epoch += 1
        elif kind != "move":
            # Hold mouse button briefly (55ms) so WebGL/Canvas/game engines never drop single-frame clicks.
            button = self._buttons["right" if kind == "right_click" else "left"]
            self._mouse.press(button)
            try:
                time.sleep(0.055)
            finally:
                self._mouse.release(button)
            self._focus_epoch += 1
        return {"px": start[0], "py": start[1]}

    def _keyboard_init(self):
        if self._keyboard is None:
            if sys.platform == "darwin" and threading.current_thread() is not threading.main_thread():
                raise Rejected("keyboard_not_prepared")
            from pynput import keyboard

            self._key_codes = {k: getattr(keyboard.Key, k) for k in _SPECIAL}
            ctrl = keyboard.Controller()
            if sys.platform == "darwin" and hasattr(ctrl, "modifiers") and hasattr(ctrl, "_mapping"):
                _ARROW_VKS = frozenset({123, 124, 125, 126})
                _FN_VKS = _ARROW_VKS | frozenset({115, 116, 117, 119, 121})

                def _mac_handle(key, is_press, _ctrl=ctrl, _Key=keyboard.Key):
                    import Quartz

                    with _ctrl.modifiers as modifiers:
                        code = key if key not in (k for k in _Key) else key.value
                        ev = code._event(modifiers, _ctrl._mapping, is_press)
                        vk = code.vk
                        if vk in _FN_VKS:
                            flags = Quartz.CGEventGetFlags(ev) | Quartz.kCGEventFlagMaskSecondaryFn
                            if vk in _ARROW_VKS:
                                flags |= Quartz.kCGEventFlagMaskNumericPad
                            Quartz.CGEventSetFlags(ev, flags)
                        Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev)

                ctrl._handle = _mac_handle
            self._keyboard = ctrl

    def prepare_input(self):
        """Read the keyboard layout on the UI thread before enabling desktop actions."""
        if sys.platform == "darwin":
            self._keyboard_init()

    def _emit_keys(self, keys, *, flash=False):
        if self.on_keys is not None:
            try:
                self.on_keys(_format_keys(keys), flash)
            except Exception:
                pass

    def _up(self, keys):
        failed = False
        changed = False
        for k in reversed(list(self._deadlines)):
            if k in keys:
                try:
                    self._keyboard.release(self._key_codes.get(k, k))
                    del self._deadlines[k]
                    self._key_epochs.pop(k, None)
                    changed = True
                except Exception:
                    failed = True
        if changed:
            self._emit_keys(self.held_keys)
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
            self.close_screen()

    def close_screen(self):
        if self._screen is not None:
            self._screen.close()
            if hasattr(self._screens, 'handle'):
                del self._screens.handle
            else:
                self._screen = None

    def _press(self, keys, seconds):
        self._keyboard_init()
        until = self._clock() + seconds
        for k in keys:
            self._check_keyboard()
            if k not in self._deadlines or self._key_epochs.get(k) != self._focus_epoch:
                self._deadlines[k] = until
                self._key_epochs[k] = self._focus_epoch
                self._keyboard.press(self._key_codes.get(k, k))
            else:
                self._deadlines[k] = max(self._deadlines[k], until)
                # Virtual pynput press() emits no OS key-repeat events; re-assert continuous
                # movement keys on renewal so games that reset key state on load/respawn recover immediately.
                if k in _REPEATABLE_MOVE_KEYS:
                    self._keyboard.press(self._key_codes.get(k, k))
        self._emit_keys(self.held_keys)

    def _chord(self, keys):
        # Modifier shortcuts are atomic; no Ctrl/Alt/Cmd survives the action.
        if len(set(keys) - _MODS) != 1:
            raise Rejected("invalid_shortcut")
        if "cmd" in keys:
            if sys.platform == "win32":
                if frozenset(keys) not in _WIN_SAFE_CHORDS:
                    raise Rejected("protected_shortcut")
            elif sys.platform != "darwin":
                raise Rejected("protected_shortcut")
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
            if sys.platform == "win32" and "cmd" in keys:
                time.sleep(0.03)
        finally:
            self.release()
        self._emit_keys(keys, flash=True)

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
        default = {"key_down": 3000, "key_hold": 800, "hotkey": 80}[kind]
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
            self._check_keyboard()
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
            if kind in KEYBOARD_INPUT:
                self._check_keyboard()
            elif kind not in {"key_up", "wait"}:
                self._check_running()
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
