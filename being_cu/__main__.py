"""Launch with python -m being_cu or the installed being-computer-use entry point."""

import sys

from PySide6.QtCore import QEvent, QObject, QStandardPaths, QTimer, QUrl, Signal, Slot
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import QApplication, QWidget

from .capture_filter import mac_capture, windows_exclude
from .config import DEFAULTS, Preferences, UserError
from .runtime import Runtime, validate_desktop_access
from .ui import Overlay


class Bridge(QObject):
    event = Signal(str, tuple)
    keys_changed = Signal(str, bool)

    def __init__(self, panel, preferences, settings):
        super().__init__(panel)
        self.panel = panel
        self.preferences = preferences
        self.settings = settings
        self.event.connect(self.display)
        self.keys_changed.connect(self.panel.takeover.set_keys)
        self.trace_dir = preferences.path.parent / "diagnostics" if preferences is not None else None
        self.runtime = Runtime(settings, lambda name, *args: self.event.emit(name, args), self.trace_dir)
        self.runtime.device.desktop.on_keys = self.keys_changed.emit
        self._affinity = {}
        if sys.platform == "darwin":
            self.runtime.device.desktop.filtered_capture = mac_capture
        if settings.get("control_enabled"):
            try:
                self.runtime.device.prepare_input()
                validate_desktop_access()
            except UserError as exc:
                panel.message("system", str(exc))
        self.runtime.start()
        panel.submitted.connect(lambda t: self.runtime.send("submit", t))
        panel.voice_changed.connect(lambda v: self.runtime.send("voice", v))
        panel.handled.connect(lambda request_id: self.runtime.send("handled", request_id))
        panel.stop_requested.connect(self.runtime.stop_now)
        panel.settings_saved.connect(self.save)
        panel.logs_requested.connect(self.open_logs)
        panel.quit_requested.connect(QApplication.instance().quit)
        panel.input_focus_changed.connect(self.update_bounds)
        QApplication.instance().installEventFilter(self)
        self.poll = QTimer(self)
        self.poll.timeout.connect(self.update_bounds)
        self.poll.start(40)
        self.update_bounds()

    def eventFilter(self, obj, event):
        if (event.type() in (QEvent.Show, QEvent.Hide, QEvent.Move, QEvent.Resize,
                            QEvent.WindowActivate, QEvent.WindowDeactivate)
                and isinstance(obj, QWidget) and obj.isWindow()):
            self.update_bounds()
        return False

    @Slot()
    def update_bounds(self):
        panel = self.panel
        device = self.runtime.device.desktop
        device.focused = panel.is_editing()
        device.owns_keyboard = panel.owns_keyboard()
        windows = [w for w in QApplication.topLevelWidgets() if w.isVisible()]
        device.blocked_rect = panel.frameGeometry().getRect()
        device.other_rects = tuple(
            w.frameGeometry().getRect() for w in windows if w is not panel and w is not panel.takeover
        )
        # The status bar is input-transparent. Include it only in the fallback image mask.
        device.passive_rect = panel.takeover.frameGeometry().getRect() if panel.takeover.isVisible() else None
        if sys.platform == "win32":
            device.scale = panel.screen().devicePixelRatio()
            handles = {int(w.winId()) for w in windows}
            self._affinity = {
                h: self._affinity[h] if h in self._affinity else windows_exclude(h) for h in handles
            }
            device.capture_excluded = bool(handles) and all(self._affinity.values())

    @Slot(str, tuple)
    def display(self, name, args):
        {
            "status": self.panel.status,
            "level": self.panel.level,
            "voice": self.panel.voice_state,
            "message": self.panel.message,
            "handoff": self.panel.yield_keyboard,
            "avoid": self.panel.avoid_pointer,
            "takeover": self.panel.begin_takeover,
            "activity": self.panel.activity,
            "intervention": self.panel.need_human,
            "resume": self.panel.resume,
            "takeover_end": self.panel.end_takeover,
        }[name](*args)
        self.update_bounds()

    @Slot(dict)
    def save(self, data):
        try:
            if data.get("control_enabled"):
                self.runtime.device.prepare_input()
            self.settings = self.preferences.save(data, self.settings)
            self.runtime.send("settings", self.settings)
        except UserError as exc:
            self.panel.set_settings(self.settings)
            self.panel.message("system", str(exc))

    @Slot()
    def open_logs(self):
        if self.trace_dir is None or not self.trace_dir.is_dir():
            self.panel.error.setText("暂无日志")
        elif not QDesktopServices.openUrl(QUrl.fromLocalFile(str(self.trace_dir))):
            self.panel.error.setText("打开失败")

    def shutdown(self):
        QApplication.instance().removeEventFilter(self)
        self.poll.stop()
        self.runtime.device.cancelled.set()
        self.runtime.send("quit")
        self.runtime.join(timeout=5)


def main():
    app = QApplication([])
    app.setApplicationName("Being Computer Use")
    app.setQuitOnLastWindowClosed(False)
    settings_dir = QStandardPaths.writableLocation(QStandardPaths.AppConfigLocation)
    if "--smoke-test" in sys.argv:
        # Exercise the packaged GUI and worker without accessing settings or devices.
        panel = Overlay(DEFAULTS)
        bridge = Bridge(panel, None, DEFAULTS.copy())
        app.aboutToQuit.connect(bridge.shutdown)
        panel.show()
        panel.show_settings()
        QTimer.singleShot(250, app.quit)
        return app.exec()
    prefs = Preferences(settings_dir)
    warning = ""
    try:
        settings = prefs.load()
        warning = prefs.asr_warning
    except UserError as exc:
        settings, warning = DEFAULTS.copy(), str(exc)
    panel = Overlay(settings)
    bridge = Bridge(panel, prefs, settings)
    app.aboutToQuit.connect(bridge.shutdown)
    if warning:
        panel.message("system", warning)
    if not settings["fast_url"]:
        panel.status("请先配置网关", False)
    elif settings.get("asr_url"):
        bridge.runtime.send("voice", True)
    panel.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
