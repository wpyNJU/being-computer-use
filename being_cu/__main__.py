"""Launch with python -m being_cu or the installed being-computer-use entry point."""

import sys

from PySide6.QtCore import QObject, QStandardPaths, QTimer, Signal, Slot
from PySide6.QtWidgets import QApplication

from .config import DEFAULTS, Preferences, UserError
from .runtime import Runtime
from .ui import Overlay


class Bridge(QObject):
    event = Signal(str, tuple)

    def __init__(self, panel, preferences, settings):
        super().__init__(panel)
        self.panel = panel
        self.preferences = preferences
        self.settings = settings
        self.event.connect(self.display)
        self.runtime = Runtime(settings, lambda name, *args: self.event.emit(name, args))
        self.runtime.start()
        panel.submitted.connect(lambda t: self.runtime.send("submit", t))
        panel.voice_changed.connect(lambda v: self.runtime.send("voice", v))
        panel.stop_requested.connect(self.runtime.stop_now)
        panel.settings_saved.connect(self.save)
        panel.quit_requested.connect(QApplication.instance().quit)
        panel.input_focus_changed.connect(self.update_bounds)
        self.poll = QTimer(self)
        self.poll.timeout.connect(self.update_bounds)
        self.poll.start(40)
        self.update_bounds()

    @Slot()
    def update_bounds(self):
        panel = self.panel
        device = self.runtime.device.desktop
        device.focused = panel.is_editing() or panel.isActiveWindow()
        device.blocked_rect = panel.frameGeometry().getRect()
        if sys.platform == "win32":
            device.scale = panel.screen().devicePixelRatio()

    @Slot(str, tuple)
    def display(self, name, args):
        {
            "status": self.panel.status,
            "level": self.panel.level,
            "voice": self.panel.voice_state,
            "message": self.panel.message,
        }[name](*args)
        self.update_bounds()

    @Slot(dict)
    def save(self, data):
        try:
            self.settings = self.preferences.save(data, self.settings)
            self.runtime.send("settings", self.settings)
        except UserError as exc:
            self.panel.set_settings(self.settings)
            self.panel.message("system", str(exc))

    def shutdown(self):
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
    except UserError as exc:
        settings, warning = DEFAULTS.copy(), str(exc)
    panel = Overlay(settings)
    bridge = Bridge(panel, prefs, settings)
    app.aboutToQuit.connect(bridge.shutdown)
    if warning:
        panel.message("system", warning)
    if not settings["fast_url"]:
        panel.status("请先配置网关", False)
    panel.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
