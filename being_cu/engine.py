"""UI-agnostic Being Computer Use core engine.

No Qt or frontend toolkit imports belong in this module. Any local shell
(PySide6 bar, orb, desktop pet) or external process (Web/Electron/SwiftUI via
IPC) interacts with the core strictly through Engine commands and JSON-safe
EngineEvent payloads.
"""

from __future__ import annotations

import os
import sys
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from .capture_filter import mac_capture
from .config import DEFAULTS, Preferences, UserError, normalized
from .runtime import Runtime, validate_desktop_access

_SECRET_KEYS = frozenset({"fast_key", "asr_key", "being_link"})


@dataclass(frozen=True)
class WindowBounds:
    """Geometry and focus state reported by the active UI shell."""

    focused: bool = False
    owns_keyboard: bool = False
    blocked_rect: tuple[int, int, int, int] | None = None
    other_rects: tuple[tuple[int, int, int, int], ...] = ()
    passive_rect: tuple[int, int, int, int] | None = None
    scale: float = 1.0
    capture_excluded: bool = False


def public_settings(settings: dict[str, Any]) -> dict[str, Any]:
    """Return a JSON-safe copy of settings with credentials stripped."""
    return {
        k: v
        for k, v in settings.items()
        if k not in _SECRET_KEYS
    }


def _pack_event(name: str, args: tuple[Any, ...]) -> dict[str, Any]:
    """Convert internal runtime callback tuples into named JSON-safe dicts."""
    if name == "status":
        return {"type": "status", "text": args[0], "busy": bool(args[1])}
    if name == "level":
        return {"type": "level", "value": float(args[0])}
    if name == "voice":
        return {"type": "voice", "active": bool(args[0])}
    if name == "message":
        return {"type": "message", "role": args[0], "text": args[1]}
    if name == "takeover":
        return {"type": "takeover", "goal": args[0]}
    if name == "activity":
        return {"type": "activity", "text": args[0]}
    if name == "intervention":
        return {"type": "intervention", "request_id": args[0], "reason": args[1]}
    if name == "avoid":
        return {"type": "avoid", "x": args[0], "y": args[1]}
    if name in ("resume", "takeover_end", "handoff"):
        return {"type": name}
    return {"type": name, "args": list(args)}


class Engine:
    """Headless coordinator for Runtime, Preferences, permissions, and events."""

    def __init__(
        self,
        preferences: Preferences | None,
        settings: dict[str, Any],
        *,
        auto_voice: bool = True,
    ):
        self.preferences = preferences
        self.settings = settings.copy()
        self.auto_voice = auto_voice
        self.trace_dir = preferences.path.parent / "diagnostics" if preferences is not None else None
        self._lock = threading.Lock()
        self._listeners: list[Callable[[dict[str, Any]], None]] = []
        self._started = False
        self._stopped = False
        self.runtime = Runtime(self.settings, self._on_runtime_event, self.trace_dir)
        self.runtime.device.desktop.on_keys = self._on_keys
        if sys.platform == "darwin":
            self.runtime.device.desktop.filtered_capture = mac_capture

    def subscribe(self, listener: Callable[[dict[str, Any]], None]) -> Callable[[], None]:
        """Register an event listener; returns an unsubscribe callable."""
        with self._lock:
            self._listeners.append(listener)

        def unsubscribe():
            with self._lock:
                if listener in self._listeners:
                    self._listeners.remove(listener)

        return unsubscribe

    def _dispatch(self, event: dict[str, Any]) -> None:
        with self._lock:
            listeners = list(self._listeners)
        for listener in listeners:
            try:
                listener(event)
            except Exception:
                pass

    def _on_runtime_event(self, name: str, *args: Any) -> None:
        self._dispatch(_pack_event(name, args))

    def _on_keys(self, label: str, active: bool) -> None:
        self._dispatch({"type": "keys", "label": label, "active": bool(active)})

    def start(self) -> None:
        if self._started:
            return
        self._started = True
        if self.settings.get("control_enabled"):
            try:
                self.runtime.device.prepare_input()
                validate_desktop_access()
            except UserError as exc:
                self._dispatch({"type": "message", "role": "system", "text": str(exc)})
        self.runtime.start()
        if not self.settings.get("fast_url"):
            self._dispatch({"type": "status", "text": "请先配置网关", "busy": False})
        elif self.auto_voice and self.settings.get("asr_url"):
            self.set_voice(True)

    def submit(self, text: str) -> None:
        self.runtime.send("submit", text)

    def stop(self) -> None:
        self.runtime.stop_now()

    def set_voice(self, active: bool) -> None:
        self.runtime.send("voice", bool(active))

    def handled(self, request_id: int) -> None:
        self.runtime.send("handled", request_id)

    def save_settings(self, data: dict[str, Any]) -> dict[str, Any]:
        """Validate, persist, and apply updated settings. Raises UserError on failure."""
        merged = normalized({**self.settings, **data})
        if merged.get("control_enabled"):
            self.runtime.device.prepare_input()
        if self.preferences is not None:
            self.settings = self.preferences.save(merged, self.settings)
        else:
            self.settings = merged
        self.runtime.send("settings", self.settings)
        self._dispatch({"type": "settings", "settings": public_settings(self.settings)})
        return self.settings

    def update_bounds(self, bounds: WindowBounds) -> None:
        """Apply UI window geometry and focus state to the desktop adapter."""
        desktop = self.runtime.device.desktop
        desktop.focused = bounds.focused
        desktop.owns_keyboard = bounds.owns_keyboard
        desktop.blocked_rect = bounds.blocked_rect
        desktop.other_rects = bounds.other_rects
        desktop.passive_rect = bounds.passive_rect
        if sys.platform == "win32":
            desktop.scale = bounds.scale
            desktop.capture_excluded = bounds.capture_excluded

    def handle_command(self, command: dict[str, Any]) -> dict[str, Any]:
        """Execute a JSON command dict (shared by local IPC and external shells)."""
        action = command.get("command") or command.get("type")
        if action == "submit":
            self.submit(str(command.get("text", "")))
            return {"ok": True}
        if action == "stop":
            self.stop()
            return {"ok": True}
        if action == "set_voice":
            self.set_voice(bool(command.get("active", False)))
            return {"ok": True}
        if action == "handled":
            self.handled(int(command["request_id"]))
            return {"ok": True}
        if action == "save_settings":
            payload = command.get("settings")
            if not isinstance(payload, dict):
                raise UserError("settings 必须是对象。")
            saved = self.save_settings(payload)
            return {"ok": True, "settings": public_settings(saved)}
        if action == "get_settings":
            return {"ok": True, "settings": public_settings(self.settings)}
        if action == "update_bounds":
            rect = command.get("blocked_rect")
            passive = command.get("passive_rect")
            others = command.get("other_rects") or ()
            self.update_bounds(
                WindowBounds(
                    focused=bool(command.get("focused", False)),
                    owns_keyboard=bool(command.get("owns_keyboard", False)),
                    blocked_rect=tuple(rect) if rect else None,
                    other_rects=tuple(tuple(r) for r in others),
                    passive_rect=tuple(passive) if passive else None,
                    scale=float(command.get("scale", 1.0)),
                    capture_excluded=bool(command.get("capture_excluded", False)),
                )
            )
            return {"ok": True}
        if action == "get_trace_dir":
            return {"ok": True, "path": str(self.trace_dir) if self.trace_dir else ""}
        raise UserError(f"不支持的命令：{action}")

    def shutdown(self) -> None:
        if self._stopped:
            return
        self._stopped = True
        self.runtime.device.cancelled.set()
        if self._started:
            self.runtime.send("quit")
            self.runtime.join(timeout=5)
        elif not self.runtime.loop.is_closed():
            self.runtime.loop.close()


def default_settings_dir() -> Path:
    """Platform config directory matching Qt's AppConfigLocation without importing Qt."""
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Preferences" / "Being Computer Use"
    if sys.platform == "win32":
        base = os.getenv("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(base) / "Being Computer Use"
    base = os.getenv("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "Being Computer Use"


def load_engine(settings_dir: Path | str | None = None, *, auto_voice: bool = True) -> tuple[Engine, str]:
    """Load Preferences and return (Engine, startup_warning)."""
    prefs = Preferences(Path(settings_dir) if settings_dir else default_settings_dir())
    warning = ""
    try:
        settings = prefs.load()
        warning = prefs.asr_warning
    except UserError as exc:
        settings, warning = DEFAULTS.copy(), str(exc)
    return Engine(prefs, settings, auto_voice=auto_voice), warning
