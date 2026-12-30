"""Minimal floating-orb UI shell demonstrating pluggable form factors over Engine."""

from __future__ import annotations

from PySide6.QtCore import QPoint, Qt, QTimer, Signal, Slot
from PySide6.QtGui import QColor, QLinearGradient, QPainter, QPen
from PySide6.QtWidgets import QApplication, QInputDialog, QMenu, QWidget

from ..engine import Engine, WindowBounds
from ..notices import Intervention, Notice, TakeoverBar


class OrbShell(QWidget):
    """Draggable floating orb: left-click toggles voice, double-click opens quick input, right-click menu."""

    engine_event = Signal(dict)

    def __init__(self, engine: Engine):
        super().__init__(
            None,
            Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool | Qt.WindowDoesNotAcceptFocus,
        )
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setAttribute(Qt.WA_ShowWithoutActivating)
        self.setFixedSize(62, 62)
        self.engine = engine
        self._voice = False
        self._busy = False
        self._level = 0.0
        self._drag: QPoint | None = None
        self._moved = False
        self.notice = Notice(self)
        self.takeover = TakeoverBar(self)
        self.intervention = Intervention(self)
        self.intervention.handled.connect(self._handled)
        self.intervention.stop.connect(self.engine.stop)
        self._pending: int | None = None
        self.engine_event.connect(self._on_event)
        self._unsubscribe = engine.subscribe(self.engine_event.emit)
        self._poll = QTimer(self)
        self._poll.timeout.connect(self._report_bounds)
        self._poll.start(60)
        geo = QApplication.primaryScreen().availableGeometry()
        self.move(geo.right() - 88, geo.bottom() - 120)

    def _handled(self):
        if self._pending is not None:
            req, self._pending = self._pending, None
            self.intervention.hide()
            self.engine.handled(req)

    def _report_bounds(self):
        self.engine.update_bounds(
            WindowBounds(
                focused=self._pending is not None or QApplication.activeModalWidget() is not None,
                owns_keyboard=self.isActiveWindow(),
                blocked_rect=self.frameGeometry().getRect(),
                passive_rect=self.takeover.frameGeometry().getRect() if self.takeover.isVisible() else None,
            )
        )

    @Slot(dict)
    def _on_event(self, event: dict):
        kind = event.get("type")
        if kind == "voice":
            self._voice = bool(event["active"])
            self.update()
        elif kind == "status":
            self._busy = bool(event["busy"])
            self.setToolTip(event["text"])
            self.update()
        elif kind == "level":
            self._level = float(event["value"])
            self.update()
        elif kind == "message":
            if event["role"] != "user":
                self.notice.present(event["role"], event["text"])
        elif kind == "takeover":
            self.takeover.start(event["goal"])
        elif kind == "activity":
            self.takeover.activity(event["text"])
        elif kind == "keys":
            self.takeover.set_keys(event["label"], event["active"])
        elif kind == "intervention":
            self._pending = None
            self.takeover.finish()
            self.intervention.hide()
            self.notice.present("human", event["reason"])
        elif kind == "resume":
            self._pending = None
            self.intervention.hide()
            self.takeover.resume()
        elif kind == "takeover_end":
            self._pending = None
            self.intervention.hide()
            self.takeover.finish()

    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        r = self.rect().adjusted(4, 4, -4, -4)
        grad = QLinearGradient(r.topLeft(), r.bottomRight())
        if self._busy:
            grad.setColorAt(0, QColor("#1e5b73"))
            grad.setColorAt(1, QColor("#10283a"))
        elif self._voice:
            grad.setColorAt(0, QColor("#1c6e68"))
            grad.setColorAt(1, QColor("#0d2830"))
        else:
            grad.setColorAt(0, QColor("#182230"))
            grad.setColorAt(1, QColor("#0c131d"))
        p.setBrush(grad)
        ring = QColor("#7be8d8") if (self._voice or self._busy) else QColor(145, 168, 198, 130)
        p.setPen(QPen(ring, 2.0 + min(2.5, self._level * 4.0)))
        p.drawEllipse(r)
        p.setPen(QColor("#e8f8f5"))
        p.drawText(r, Qt.AlignCenter, "●" if self._busy else ("🎙" if self._voice else "B"))

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self._drag = event.globalPosition().toPoint() - self.frameGeometry().topLeft()
            self._moved = False
        elif event.button() == Qt.RightButton:
            menu = QMenu(self)
            menu.addAction("输入文字指令…", self._prompt_text)
            menu.addAction("关闭语音" if self._voice else "开启语音", lambda: self.engine.set_voice(not self._voice))
            menu.addAction("停止当前操作", self.engine.stop)
            menu.addSeparator()
            menu.addAction("退出 Being", QApplication.instance().quit)
            menu.exec(event.globalPosition().toPoint())

    def mouseMoveEvent(self, event):
        if self._drag is not None and event.buttons() & Qt.LeftButton:
            self._moved = True
            self.move(event.globalPosition().toPoint() - self._drag)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.LeftButton and not self._moved:
            self.engine.set_voice(not self._voice)
        self._drag = None

    def mouseDoubleClickEvent(self, _):
        self._prompt_text()

    def _prompt_text(self):
        text, ok = QInputDialog.getText(self, "Being", "输入任务或问题：")
        if ok and text.strip():
            self.engine.submit(text.strip())

    def shutdown(self):
        self._poll.stop()
        self._unsubscribe()
        self.engine.shutdown()


def run(engine: Engine, *, warning: str = "", smoke_test: bool = False) -> int:
    app = QApplication.instance() or QApplication([])
    app.setApplicationName("Being Computer Use")
    app.setQuitOnLastWindowClosed(False)
    orb = OrbShell(engine)
    app.aboutToQuit.connect(orb.shutdown)
    engine.start()
    if smoke_test:
        orb.show()
        QTimer.singleShot(250, app.quit)
        return app.exec()
    if warning:
        orb.notice.present("system", warning)
    orb.show()
    return app.exec()
