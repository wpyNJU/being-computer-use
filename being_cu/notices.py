"""Reusable, independent surfaces for replies, active control and user handoff."""

import math
import time

from PySide6.QtCore import QEvent, QPointF, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QLinearGradient, QPainter, QPen, QTextOption
from PySide6.QtWidgets import (
    QApplication, QHBoxLayout, QLabel, QPushButton, QSizePolicy, QTextEdit, QVBoxLayout, QWidget,
)


_STYLE = """
QLabel, QTextEdit, QPushButton { background:transparent; border:none; color:#edf0f8; font-size:13px; }
QScrollBar:vertical { background:transparent; width:5px; margin:0; }
QScrollBar::handle:vertical { background:#526076; border-radius:2px; min-height:22px; }
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height:0; }
QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical { background:transparent; }
QPushButton { border-radius:10px; background:#303649; }
QPushButton:hover { background:#40485c; }
QPushButton#handled { background:#b8e7de; color:#122c2e; font-weight:600; }
QPushButton#handled:hover { background:#d1fff2; }
QPushButton:pressed, QPushButton#handled:pressed { background:#689e99; }
"""


class _Surface(QWidget):
    def __init__(self, parent, *, passive=True):
        flags = Qt.Tool | Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.NoDropShadowWindowHint
        if passive:
            flags |= Qt.WindowDoesNotAcceptFocus
        super().__init__(parent, flags)
        self.setWindowTitle("Being")
        self.setFocusPolicy(Qt.NoFocus)
        self.setAttribute(Qt.WA_ShowWithoutActivating)
        self.setAttribute(Qt.WA_MacAlwaysShowToolWindow)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setStyleSheet(_STYLE)
        self._palette = ("#162e37", "#1c2234", "#23213a", "#465566")

    def _area(self, screen=None):
        return (screen or self.parentWidget().screen()).availableGeometry().adjusted(16, 12, -16, -16)

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        c0, c1, c2, border = self._palette
        gradient = QLinearGradient(0, 0, self.width(), self.height())
        gradient.setColorAt(0, QColor(c0))
        gradient.setColorAt(0.55, QColor(c1))
        gradient.setColorAt(1, QColor(c2))
        painter.setBrush(gradient)
        painter.setPen(QPen(QColor(border), 1.6 if border != "#465566" else 1))
        painter.drawRoundedRect(QRectF(self.rect()).adjusted(.5, .5, -.5, -.5), 17, 17)


class _Body(QTextEdit):
    def __init__(self):
        super().__init__()
        self.setReadOnly(True)
        self.setAcceptRichText(False)
        self.setFocusPolicy(Qt.NoFocus)
        self.setContextMenuPolicy(Qt.NoContextMenu)
        self.setWordWrapMode(QTextOption.WrapAtWordBoundaryOrAnywhere)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.document().setDocumentMargin(0)

    def fit(self, text, width, limit):
        # The first layout otherwise measures a hidden QTextEdit at its default width.
        self.setFixedWidth(width)
        self.ensurePolished()
        self.setPlainText(text)
        self.document().setTextWidth(width)
        if self.document().size().height() + 2 > limit:
            self.document().setTextWidth(width - self.verticalScrollBar().sizeHint().width())
        self.setFixedHeight(min(limit, math.ceil(self.document().size().height()) + 2))
        self.verticalScrollBar().setValue(0)


class Notice(_Surface):
    """One replaceable message. Scrolling never steals keyboard focus."""

    def __init__(self, parent):
        super().__init__(parent)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 13, 16, 14)
        layout.setSpacing(7)
        header = QHBoxLayout()
        self.title = QLabel()
        hint = QLabel("点击关闭")
        hint.setStyleSheet("color:#9eaac1; font-size:11px")
        header.addWidget(self.title)
        header.addStretch()
        header.addWidget(hint)
        layout.addLayout(header)
        self.body = _Body()
        self.body.setTextInteractionFlags(Qt.NoTextInteraction)
        layout.addWidget(self.body)
        self.setCursor(Qt.PointingHandCursor)
        self.body.viewport().setCursor(Qt.PointingHandCursor)
        for child in (self.title, hint, self.body, self.body.viewport()):
            child.installEventFilter(self)

    def present(self, role: str, text: str):
        if not text.strip():
            return
        title, color = "Being", "#93ebdb"
        self._palette = ("#162e37", "#1c2234", "#23213a", "#465566")
        if role == "summary":
            title, color = "✓ 任务完成", "#ffd166"
            self._palette = ("#3d2c12", "#2e2316", "#241d1c", "#f5b841")
        elif role == "human":
            title, color = "需要你处理", "#ffb4a8"
            self._palette = ("#3b1e24", "#2b1d28", "#231c2e", "#e07a7a")
        elif role == "user":
            title, color = "你", "#b0caff"
        elif role in ("system", "error"):
            title, color = "提示", "#ffb4a8"
        self.title.setText(title)
        self.title.setStyleSheet(f"font-weight:600; color:{color}")
        self.update()
        area = self._area()
        width = min(area.width(), 330)
        self.body.fit(text, width - 32, min(236, area.height() - 56))
        self.setFixedSize(width, self.layout().sizeHint().height())
        self.move(area.bottomRight() - self.rect().bottomRight())
        self.show()

    def eventFilter(self, obj, event):
        if event.type() == QEvent.MouseButtonRelease:
            self.hide()
            return True
        return super().eventFilter(obj, event)

    def mouseReleaseEvent(self, event):
        self.hide()


class TakeoverBar(_Surface):
    def __init__(self, parent):
        super().__init__(parent)
        self.setWindowFlag(Qt.WindowTransparentForInput)
        row = QHBoxLayout(self)
        row.setContentsMargins(30, 0, 12, 0)
        row.setSpacing(12)
        self.label = QLabel()
        self.label.setTextFormat(Qt.PlainText)
        self.label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.keys_badge = QLabel()
        self.keys_badge.setTextFormat(Qt.PlainText)
        self.keys_badge.setStyleSheet(
            "color:#8cf4e8; font-size:12px; font-weight:600; background:#1f3842;"
            " border:1px solid #488a8f; padding:2px 8px; border-radius:7px"
        )
        self.keys_badge.hide()
        self.clock = QLabel("00:00")
        self.clock.setStyleSheet("color:#a7e9de; font-size:12px")
        hint = QLabel("Esc 退出")
        hint.setStyleSheet("color:#d5d9eb; font-size:12px; background:#32354d; padding:4px 8px; border-radius:8px")
        row.addWidget(self.label, 1)
        row.addWidget(self.keys_badge, 0, Qt.AlignVCenter)
        row.addWidget(self.clock)
        row.addWidget(hint, 0, Qt.AlignVCenter)
        self.timer = QTimer(self, interval=100)
        self.timer.timeout.connect(self._tick)
        self._key_flash = QTimer(self, singleShot=True)
        self._key_flash.timeout.connect(self._clear_keys)
        self.running = False
        self._elapsed = 0.0

    def start(self, goal: str):
        self.finish()
        area = self._area(QApplication.primaryScreen())
        self.setFixedSize(min(area.width(), 430), 38)
        self.move(area.center().x() - self.rect().center().x(), area.top())
        self.layout().activate()
        self.activity(goal)
        self.running = True
        self.resume()

    def set_keys(self, text: str, flash: bool = False):
        self._key_flash.stop()
        if not text or not self.running:
            self.keys_badge.clear()
            self.keys_badge.hide()
            return
        self.keys_badge.setText(text)
        self.keys_badge.show()
        if flash:
            self._key_flash.start(800)

    def _clear_keys(self):
        self.keys_badge.clear()
        self.keys_badge.hide()

    def activity(self, text: str):
        line = " ".join(text.split()) or "正在接管"
        self.label.setText(self.label.fontMetrics().elidedText(line, Qt.ElideRight, self.label.width()))

    def pause(self):
        if self.timer.isActive():
            self._elapsed += time.monotonic() - self._started
            self.timer.stop()
        self._key_flash.stop()
        self._clear_keys()
        self.hide()

    def resume(self):
        if self.running and not self.timer.isActive():
            self._started = time.monotonic()
            self.timer.start()
            self._tick()
            self.show()

    def finish(self):
        self.timer.stop()
        self._key_flash.stop()
        self._clear_keys()
        self.hide()
        self.running = False
        self._elapsed = 0.0
        self.clock.setText("00:00")
        self.label.clear()

    def _tick(self):
        seconds = int(self._elapsed + time.monotonic() - self._started)
        self.clock.setText(f"{seconds // 60:02}:{seconds % 60:02}")
        self.update(8, 10, 18, 18)

    def paintEvent(self, event):
        super().paintEvent(event)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor("#71e4ce"))
        painter.setOpacity(.22 + .12 * math.sin(3 * time.monotonic()))
        painter.drawEllipse(QPointF(17, 19), 7, 7)
        painter.setOpacity(1)
        painter.drawEllipse(QPointF(17, 19), 3.5, 3.5)


class Intervention(_Surface):
    handled = Signal()
    stop = Signal()

    def __init__(self, parent):
        super().__init__(parent, passive=False)
        self._drag = None
        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 17, 18, 18)
        layout.setSpacing(14)
        title = QLabel("接管已暂停，请你处理")
        title.setCursor(Qt.OpenHandCursor)
        title.setStyleSheet("font-size:15px; font-weight:600; color:#b8e7de")
        layout.addWidget(title)
        self.reason = _Body()
        layout.addWidget(self.reason)
        row = QHBoxLayout()
        row.setSpacing(10)
        self.stop_button = QPushButton("停止接管")
        self.handled_button = QPushButton("已经处理")
        self.handled_button.setObjectName("handled")
        for button in (self.stop_button, self.handled_button):
            button.setAutoDefault(False)
            button.setDefault(False)
            button.setFixedHeight(34)
            button.setCursor(Qt.PointingHandCursor)
            row.addWidget(button)
        layout.addLayout(row)
        self.stop_button.clicked.connect(self.close)
        self.handled_button.clicked.connect(self._handled)

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self._drag = event.globalPosition().toPoint() - self.pos()

    def mouseMoveEvent(self, event):
        if self._drag is not None:
            self.move(event.globalPosition().toPoint() - self._drag)

    def mouseReleaseEvent(self, event):
        self._drag = None

    def present(self, reason: str):
        area = self._area()
        width = min(344, area.width())
        self.reason.fit(reason, width - 36, min(220, area.height() - 126))
        self.setFixedSize(width, self.layout().sizeHint().height())
        self.move(area.center() - self.rect().center())
        self.show()

    def _handled(self):
        self.hide()
        self.handled.emit()

    def closeEvent(self, event):
        self.hide()
        self.stop.emit()
        event.accept()
