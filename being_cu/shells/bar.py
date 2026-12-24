"""Default single-line floating bar UI shell backed by Engine."""

from __future__ import annotations

import sys

from PySide6.QtCore import QEvent, QObject, QTimer, QUrl, Signal, Slot
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import QApplication, QWidget

from ..capture_filter import windows_exclude
from ..config import UserError
from ..engine import Engine, WindowBounds, _pack_event
from ..ui import Overlay


class BarBridge(QObject):
    """Qt adapter connecting Overlay (bar shell) to the UI-agnostic Engine."""

    engine_event = Signal(dict)

    def __init__(self, panel, preferences, settings, *, engine: Engine | None = None):
        super().__init__(panel)
        self.panel = panel
        self.preferences = preferences
        self.engine = engine or Engine(preferences, settings, auto_voice=False)
        self.runtime = self.engine.runtime
        self.trace_dir = self.engine.trace_dir
        self._affinity = {}
        self.engine_event.connect(self.display)
        self._unsubscribe = self.engine.subscribe(self.engine_event.emit)
        self.engine.start()
        panel.submitted.connect(self.engine.submit)
        panel.voice_changed.connect(self.engine.set_voice)
        panel.handled.connect(self.engine.handled)
        panel.stop_requested.connect(self.engine.stop)
        panel.settings_saved.connect(self.save)
        panel.logs_requested.connect(self.open_logs)
        panel.quit_requested.connect(QApplication.instance().quit)
        panel.input_focus_changed.connect(self.update_bounds)
        QApplication.instance().installEventFilter(self)
        self.poll = QTimer(self)
        self.poll.timeout.connect(self.update_bounds)
        self.poll.start(40)
        self.update_bounds()

    @property
    def settings(self):
        return self.engine.settings

    @settings.setter
    def settings(self, value):
        self.engine.settings = value

    def eventFilter(self, obj, event):
        if (
            event.type()
            in (QEvent.Show, QEvent.Hide, QEvent.Move, QEvent.Resize, QEvent.WindowActivate, QEvent.WindowDeactivate)
            and isinstance(obj, QWidget)
            and obj.isWindow()
        ):
            self.update_bounds()
        return False

    @Slot()
    def update_bounds(self):
        panel = self.panel
        windows = [w for w in QApplication.topLevelWidgets() if w.isVisible()]
        other_rects = tuple(
            w.frameGeometry().getRect() for w in windows if w is not panel and w is not panel.takeover
        )
        passive_rect = panel.takeover.frameGeometry().getRect() if panel.takeover.isVisible() else None
        scale = 1.0
        capture_excluded = False
        if sys.platform == "win32":
            scale = panel.screen().devicePixelRatio()
            handles = {int(w.winId()) for w in windows}
            self._affinity = {
                h: self._affinity[h] if h in self._affinity else windows_exclude(h) for h in handles
            }
            capture_excluded = bool(handles) and all(self._affinity.values())
        self.engine.update_bounds(
            WindowBounds(
                focused=panel.is_editing(),
                owns_keyboard=panel.owns_keyboard(),
                blocked_rect=panel.frameGeometry().getRect(),
                other_rects=other_rects,
                passive_rect=passive_rect,
                scale=scale,
                capture_excluded=capture_excluded,
            )
        )

    @Slot(dict)
    def display(self, event, args=None):
        if isinstance(event, str):
            event = _pack_event(event, args or ())
        kind = event.get("type")
        if kind == "status":
            self.panel.status(event["text"], event["busy"])
        elif kind == "level":
            self.panel.level(event["value"])
        elif kind == "voice":
            self.panel.voice_state(event["active"])
        elif kind == "message":
            self.panel.message(event["role"], event["text"])
        elif kind == "handoff":
            self.panel.yield_keyboard()
        elif kind == "avoid":
            self.panel.avoid_pointer(event["x"], event["y"])
        elif kind == "takeover":
            self.panel.begin_takeover(event["goal"])
        elif kind == "activity":
            self.panel.activity(event["text"])
        elif kind == "keys":
            self.panel.takeover.set_keys(event["label"], event["active"])
        elif kind == "intervention":
            self.panel.need_human(event["request_id"], event["reason"])
        elif kind == "resume":
            self.panel.resume()
        elif kind == "takeover_end":
            self.panel.end_takeover()
        self.update_bounds()

    @Slot(dict)
    def save(self, data):
        try:
            self.engine.save_settings(data)
        except UserError as exc:
            self.panel.set_settings(self.engine.settings)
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
        self._unsubscribe()
        self.engine.shutdown()


def run(engine: Engine, *, warning: str = "", smoke_test: bool = False) -> int:
    app = QApplication.instance() or QApplication([])
    app.setApplicationName("Being Computer Use")
    app.setQuitOnLastWindowClosed(False)
    panel = Overlay(engine.settings)
    bridge = BarBridge(panel, engine.preferences, engine.settings, engine=engine)
    app.aboutToQuit.connect(bridge.shutdown)
    if smoke_test:
        panel.show()
        panel.show_settings()
        QTimer.singleShot(250, app.quit)
        return app.exec()
    if warning:
        panel.message("system", warning)
    panel.show()
    return app.exec()
