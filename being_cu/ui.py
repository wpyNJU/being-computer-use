"""Being floating control surface. All widgets live on the Qt GUI thread."""

import math

from PySide6.QtCore import QPointF, QRectF, QSize, Qt, QTimer, Signal
from PySide6.QtGui import (
    QColor,
    QIcon,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QRadialGradient,
    QTextOption,
)
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMenu,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

_ICONS = {
    "settings": '<circle cx="12" cy="12" r="3"/><path d="M9 4l.6-2h4.8l.6 2 2.2 1.3 2-.5 2.4 4.1-1.5 1.6v3l1.5 1.6-2.4 4.1-2-.5L15 20l-.6 2H9.6L9 20l-2.2-1.3-2 .5-2.4-4.1 1.5-1.6v-3L2.4 8.9l2.4-4.1 2 .5Z"/>',
    "collapse": '<path d="M5 12h14"/>',
    "expand": '<path d="m6 9 6 6 6-6"/>',
    "close": '<path d="m6 6 12 12M6 18 18 6"/>',
    "mic": '<rect x="9" y="2" width="6" height="13" rx="3"/><path d="M5 10v1a7 7 0 0 0 14 0v-1m-7 7v4m-3 0h6"/>',
    "mute": '<path d="M15 9V5a3 3 0 0 0-6 0v1m0 4v1a3 3 0 0 0 4 3M5 10v1a7 7 0 0 0 11.8 5m2.2-4v-2m-7 8v3m-3 0h6M3 3l18 18"/>',
    "keyboard": '<rect x="1" y="5" width="22" height="14" rx="3"/><path d="M5 9h.1M9.5 9h.1m4.8 0h.1m4.4 0h.1M5 12h.1M9.5 12h.1m4.8 0h.1m4.4 0h.1M8 15h8"/>',
    "send": '<path d="M12 20V4M5 11l7-7 7 7" stroke-width="2.4"/>',
    "stop": '<rect x="6" y="6" width="12" height="12" rx="2" fill="#ff9eaa"/>',
    "back": '<path d="M20 12H4m7-7-7 7 7 7"/>',
    "logo": """<defs><linearGradient id="g" x2="0.85" y2="1">
      <stop stop-color="#96f5ec"/><stop offset=".5" stop-color="#98bcff"/>
      <stop offset="1" stop-color="#baa1ff"/></linearGradient></defs>
      <path fill="url(#g)" stroke="none" d="M5 8a2 2 0 0 0-4 0v8a2 2 0 0 0 4 0ZM11 4a2 2 0 0 0-4 0v16a2 2 0 0 0 4 0ZM17 7a2 2 0 0 0-4 0v10a2 2 0 0 0 4 0ZM23 10a2 2 0 0 0-4 0v4a2 2 0 0 0 4 0Z"/>""",
}


def _icon(name, color="#c2c6d3"):
    svg = (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" '
        f'fill="none" stroke="{color}" stroke-width="1.8" stroke-linecap="round" '
        f'stroke-linejoin="round">{_ICONS[name]}</svg>'
    )
    image = QPixmap(64, 64)
    image.fill(Qt.transparent)
    painter = QPainter(image)
    QSvgRenderer(svg.encode()).render(painter)
    painter.end()
    return QIcon(image)


def _button(name, tip, callback, text="", color="#c2c6d3", size=17):
    b = QPushButton(_icon(name, color), text)
    b.setIconSize(QSize(size, size))
    b.setAccessibleName(tip)
    b.setToolTip(tip)
    b.setCursor(Qt.PointingHandCursor)
    b.setFocusPolicy(Qt.NoFocus)
    b.clicked.connect(callback)
    b.setFixedSize(76 if text else 30, 30)
    return b


def _layout(parent, kind=QVBoxLayout, gap=0):
    layout = kind(parent)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setSpacing(gap)
    return layout


class _Ribbon(QWidget):
    """Idle artwork drawn once at display scale. It is not a simulated audio meter."""

    def __init__(self):
        super().__init__()
        self.setFixedHeight(76)
        self.cache = None

    def paintEvent(self, event):
        scale = self.devicePixelRatioF()
        if (
            not self.cache
            or self.cache.devicePixelRatio() != scale
            or self.cache.width() != round(self.width() * scale)
        ):
            w, h = self.width(), self.height()
            self.cache = QPixmap(round(w * scale), round(h * scale))
            self.cache.setDevicePixelRatio(scale)
            self.cache.fill(Qt.transparent)
            p = QPainter(self.cache)
            p.setRenderHint(QPainter.Antialiasing)
            for i, palette in enumerate(
                (("#8affed", "#778dfc", "#bdadff"), ("#a2daff", "#c6b4ff", "#73e5e9"))
            ):
                grad = QLinearGradient(0, 0, w, 0)
                for f, c in zip((0, 0.16, 0.5, 0.84, 1), ("transparent", *palette, "transparent")):
                    grad.setColorAt(f, QColor(c))
                p.setPen(QPen(grad, 0.8))
                for row in range(23):
                    phase = row / 22
                    p.setOpacity(0.23 + 0.42 * phase)
                    path = QPainterPath()
                    for col in range(121):
                        x = col / 120
                        y = h / 2 + math.sin(x * math.pi) ** 1.7 * (
                            25 * math.sin(11 * x + 1.5 * phase + 2.2 * i)
                            + 10 * math.cos(18 * x - phase + i)
                        )
                        (path.lineTo if col else path.moveTo)(w * x, y)
                    p.drawPath(path)
            p.end()
        QPainter(self).drawPixmap(0, 0, self.cache)


class _Meter(QWidget):
    def __init__(self):
        super().__init__()
        self.samples = [0.0] * 23
        self.setFixedSize(91, 24)

    def push(self, level):
        self.samples = self.samples[1:] + [min(1.0, max(0.0, level))]
        self.update()

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setPen(QPen(QColor("#8ce2d4"), 2.4, Qt.SolidLine, Qt.RoundCap))
        for index, sample in enumerate(self.samples):
            height = max(0.3, math.sqrt(sample) * 10)
            x = 2 + 4 * index
            p.drawLine(QPointF(x, 12 - height), QPointF(x, 12 + height))


class _Message(QTextEdit):
    """Read-only, selectable plain text. Long unbroken strings wrap, too."""

    def __init__(self, text, role):
        super().__init__()
        self.setReadOnly(True)
        self.setFocusPolicy(Qt.NoFocus)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setWordWrapMode(QTextOption.WrapAtWordBoundaryOrAnywhere)
        self.document().setDocumentMargin(0)
        if role == "user":
            style = "background:#333b54; color:#eef1ff; border-radius:14px; padding:9px 13px;"
        elif role == "system":
            style = "color:#ffb4a8; font-size:13px; padding:3px;"
        else:
            style = "color:#edf0f8; padding:2px;"
        self.setStyleSheet(style)
        self.setPlainText(text)
        self.role = role

    def fit(self):
        self.ensurePolished()
        width = 315
        if self.role == "user":
            measure = self.fontMetrics().horizontalAdvance
            width = min(305, max(50, max(map(measure, self.toPlainText().split("\n"))) + 32))
        self.setFixedWidth(width)
        margins = self.contentsMargins()
        self.document().setTextWidth(width - margins.left() - margins.right())
        self.setFixedHeight(
            math.ceil(self.document().size().height()) + margins.top() + margins.bottom() + 2
        )

    def wheelEvent(self, event):
        event.ignore()

    def contextMenuEvent(self, event):
        menu = QMenu(self)
        menu.setStyleSheet(
            "QMenu{background:#252733;color:white;padding:6px} QMenu::item:selected{background:#404961}"
        )
        selected = self.textCursor().hasSelection()
        copy = menu.addAction("复制所选" if selected else "复制消息")
        if menu.exec(event.globalPos()) == copy:
            if selected:
                self.copy()
            else:
                QApplication.clipboard().setText(self.toPlainText())
        menu.deleteLater()


_STYLE = """
QWidget { color:#eceff9; font-size:14px; }
QFrame, QScrollArea, QLineEdit, QPushButton { border:none; background:transparent; }
QPushButton { border-radius:10px; color:#d1d7e6; }
QPushButton:hover { background:#20ffffff; }
QPushButton:pressed { background:#33ffffff; }
QPushButton#send, QPushButton#save { background:#b8e7de; color:#122c2e; font-weight:600; }
QPushButton#send:hover, QPushButton#save:hover { background:#d1fff2; }
QPushButton#send:disabled { background:#363d50; }
QPushButton#stop { background:#4c2f3e; }
QPushButton#stop:hover { background:#683a4b; }
QLineEdit { color:#f8faff; selection-background-color:#486585; }
QFrame#bar { background:#222633; border-radius:17px; border:1px solid #42485a; }
QFrame#bar[voice="true"] { border:1px solid #497570; background:#1e3236; }
QLineEdit[field="true"] { padding:5px 8px; background:#222633; border:1px solid #404655; border-radius:8px; }
QLineEdit[field="true"]:focus { border-color:#8edbcd; }
QScrollBar:vertical { background:transparent; width:5px; margin:0; }
QScrollBar::handle:vertical { background:#48505e; border-radius:2px; min-height:22px; }
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height:0; }
QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical { background:transparent; }
QToolTip { background:#2e3444; color:white; padding:4px; border:0; }
"""


class Overlay(QWidget):
    submitted = Signal(str)
    voice_changed = Signal(bool)
    stop_requested = Signal()
    settings_saved = Signal(dict)
    quit_requested = Signal()
    input_focus_changed = Signal(bool)

    def __init__(self, settings: dict):
        super().__init__(
            None, Qt.Tool | Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.NoDropShadowWindowHint
        )
        self.setWindowTitle("Being")
        self.setWindowIcon(_icon("logo"))
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setAttribute(Qt.WA_ShowWithoutActivating)
        self.setAttribute(Qt.WA_MacAlwaysShowToolWindow)
        self.setStyleSheet(_STYLE)
        self.setFocusPolicy(Qt.NoFocus)
        self._settings = settings.copy()
        self._drag = None
        self._compact = self._voice = self._busy = self._configuring = False
        self._status = "就绪"
        self._outer = _layout(self)
        self._outer.setContentsMargins(22, 18, 22, 22)

        header = QWidget()
        header.setFixedHeight(34)
        row = _layout(header, QHBoxLayout, 2)
        logo = QLabel()
        logo.setPixmap(_icon("logo").pixmap(QSize(25, 25), self.devicePixelRatioF()))
        row.addWidget(logo)
        row.addSpacing(5)
        self.title = QLabel("Being")
        self.title.setStyleSheet("font-size:18px; font-weight:650; letter-spacing:-0.5px")
        row.addWidget(self.title)
        row.addSpacing(10)
        self.dot = QLabel()
        self.dot.setFixedSize(7, 7)
        row.addWidget(self.dot)
        row.addSpacing(4)
        self.info = QLabel()
        self.info.setStyleSheet("color:#b5bfce;font-size:12px;")
        self.info.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        row.addWidget(self.info, 1)
        self.stop = _button("stop", "停止任务 (Esc)", self.stop_requested.emit)
        self.stop.setObjectName("stop")
        self.stop.hide()
        row.addWidget(self.stop)
        self.gear = _button("settings", "连接与权限", self.show_settings)
        self.fold = _button("collapse", "收起", self._toggle_compact)
        row.addWidget(self.gear)
        row.addWidget(self.fold)
        row.addWidget(_button("close", "退出 Being", self.quit_requested.emit))
        self._outer.addWidget(header)

        self.ribbon = _Ribbon()
        self._outer.addWidget(self.ribbon)
        self.log = QScrollArea()
        self.log.setWidgetResizable(True)
        self.log.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.log.viewport().setAutoFillBackground(False)
        content = QWidget()
        self.rows = _layout(content, gap=12)
        self._row_heights = []
        self.rows.setContentsMargins(1, 13, 7, 17)
        self.rows.setAlignment(Qt.AlignTop)
        self.log.setWidget(content)
        self.log.verticalScrollBar().rangeChanged.connect(self._scroll_end)
        content.setAutoFillBackground(False)
        self._outer.addWidget(self.log)
        self._build_bar()
        self._build_settings()
        self._refresh()
        area = self.screen().availableGeometry()
        self.move(area.right() - self.width() - 15, area.top() + 12)
        QApplication.instance().focusChanged.connect(self._focus_change)

    def _build_bar(self):
        self.bar = QFrame()
        self.bar.setObjectName("bar")
        self.bar.setFixedHeight(52)
        row = _layout(self.bar, QHBoxLayout, 8)
        row.setContentsMargins(4, 0, 9, 0)
        self.mode = _button("mic", "切换输入模式", self._toggle_voice, "语音")
        row.addWidget(self.mode)
        line = QFrame()
        line.setFixedSize(1, 19)
        line.setStyleSheet("background:#464d5e;")
        row.addWidget(line)
        self.entry = QLineEdit()
        self.entry.setFocusPolicy(Qt.ClickFocus)
        self.entry.setAccessibleName("文字指令")
        self.entry.setPlaceholderText("输入任务或问题…")
        self.entry.setMaxLength(6000)
        self.entry.returnPressed.connect(self._submit)
        row.addWidget(self.entry, 1)
        self.listening = QLabel("语音输入")
        self.listening.setStyleSheet("color:#a3f5df; font-size:13px")
        row.addWidget(self.listening, 1)
        self.meter = _Meter()
        row.addWidget(self.meter)
        self.send = _button("send", "发送 (Enter)", self._submit, color="#193737", size=20)
        self.send.setObjectName("send")
        self.send.setFixedSize(34, 34)
        self.send.setEnabled(False)
        self.entry.textChanged.connect(lambda text: self.send.setEnabled(bool(text.strip())))
        row.addWidget(self.send)
        self.mute = _button("mute", "结束语音输入", self._toggle_voice, color="#ffb0ac")
        row.addWidget(self.mute)
        self._outer.addWidget(self.bar)

    def _build_settings(self):
        self.panel = QScrollArea()
        self.panel.setWidgetResizable(True)
        self.panel.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        panel = QWidget()
        self.panel.setWidget(panel)
        panel.setAutoFillBackground(False)
        self.panel.viewport().setAutoFillBackground(False)
        form = _layout(panel, gap=7)
        form.setContentsMargins(1, 10, 6, 2)
        self.fields = {}

        def field(name, label, secret=False):
            edit = self.fields[name] = QLineEdit()
            edit.setProperty("field", True)
            edit.setFixedHeight(32)
            edit.setAccessibleName(label)
            edit.setPlaceholderText(label)
            if secret:
                edit.setEchoMode(QLineEdit.Password)
            return edit

        for service, title, example in (
            ("fast", "Qwen4 快慢脑共享网关", "wss://host/ws/cua"),
            ("asr", "语音转写  ·  桌面直连", "http://127.0.0.1:8001/v1/audio/transcriptions"),
        ):
            form.addWidget(QLabel(title))
            url = field(service + "_url", example)
            url.setAccessibleName(title + "地址")
            form.addWidget(url)
            key = field(service + "_key", "API 密钥（可选）", True)
            key.setAccessibleName(title + "密钥")
            form.addWidget(key)
            url.textEdited.connect(lambda _text, target=key: target.clear())
            form.addSpacing(4)
        names = QHBoxLayout()
        for model, label in (("model", "快慢脑模型"), ("asr_model", "转写模型")):
            box = QVBoxLayout()
            box.addWidget(QLabel(label))
            box.addWidget(field(model, label))
            names.addLayout(box)
        form.addLayout(names)
        hint = QLabel("快慢脑实际使用的模型由网关配置决定。")
        hint.setStyleSheet("color:#acb6c8; font-size:12px")
        form.addWidget(hint)
        self.allow = QCheckBox("允许查看屏幕并控制鼠标和键盘")
        self.allow.setCursor(Qt.PointingHandCursor)
        form.addWidget(self.allow)
        note = QLabel(
            "勾选后，即使只提问也会向网关发送屏幕画面。语音直发转写服务，转写文字交给 Qwen4，音频不经过网关。密钥存入系统凭证库。"
        )
        note.setWordWrap(True)
        note.setStyleSheet("color:#acb6c8; font-size:12px")
        form.addWidget(note)
        form.addStretch()
        self._outer.addWidget(self.panel)
        self.actions = QWidget()
        row = _layout(self.actions, QHBoxLayout, 10)
        row.setContentsMargins(0, 10, 0, 0)
        self.error = QLabel()
        self.error.setWordWrap(True)
        self.error.setStyleSheet("color:#ffb4a8;font-size:12px")
        row.addWidget(self.error, 1)
        for label, callback in (("取消", self._cancel), ("保存", self._save)):
            b = QPushButton(label)
            b.setFixedSize(65, 34)
            b.clicked.connect(callback)
            b.setCursor(Qt.PointingHandCursor)
            row.addWidget(b)
        b.setObjectName("save")
        self._outer.addWidget(self.actions)

    def _toggle_compact(self):
        self._compact = not self._compact
        if self._compact:
            self.entry.clearFocus()
        self._refresh()

    def _refresh(self):
        normal = not self._configuring and not self._compact
        history = self.rows.count() > 0
        self.panel.setVisible(self._configuring)
        self.actions.setVisible(self._configuring)
        self.gear.setVisible(normal)
        self.fold.setVisible(not self._configuring)
        self.fold.setIcon(_icon("expand" if self._compact else "collapse"))
        self.fold.setToolTip("展开" if self._compact else "收起")
        self.ribbon.setVisible(normal and not history)
        self.log.setVisible(normal and history)
        self.bar.setVisible(normal)
        self.title.setText("连接与权限" if self._configuring else "Being")
        self._outer.setContentsMargins(22, 18, 22, 18 if self._compact else 22)
        area = self.screen().availableGeometry()
        width = min(area.width(), 304 if self._compact else 412)
        content_height = 30 + sum(self._row_heights) + 12 * (len(self._row_heights) - 1)
        chat_height = max(215, min(384, 127 + content_height))
        height = 70 if self._compact else 540 if self._configuring else chat_height if history else 202
        prev = self.geometry()
        self.setFixedSize(width, min(height, area.height()))
        if self.isVisible():
            x, y = prev.x(), prev.y()
            if prev.center().x() > area.center().x():
                x += prev.width() - self.width()
            if prev.center().y() > area.center().y():
                y += prev.height() - self.height()
            self.move(
                max(area.left(), min(x, area.right() + 1 - self.width())),
                max(area.top(), min(y, area.bottom() + 1 - self.height())),
            )
        self.status(self._status, self._busy)
        self.voice_state(self._voice)

    def message(self, role: str, text: str):
        if not text.strip():
            return
        container = QWidget()
        row = _layout(container, QHBoxLayout, 9)
        if role == "user":
            row.addStretch()
        elif role == "assistant":
            icon = QLabel()
            icon.setPixmap(_icon("logo").pixmap(QSize(18, 18), self.devicePixelRatioF()))
            icon.setFixedSize(19, 23)
            row.addWidget(icon, 0, Qt.AlignTop)
        bubble = _Message(text, role)
        row.addWidget(bubble)
        if role != "user":
            row.addStretch()
        self.rows.addWidget(container)
        bubble.fit()
        self._row_heights.append(max(bubble.height(), 23))
        if self.rows.count() > 120:
            self._row_heights.pop(0)
            self.rows.takeAt(0).widget().deleteLater()
        if not self._compact and not self._configuring:
            self._refresh()
        QTimer.singleShot(0, self._scroll_end)

    def _scroll_end(self):
        scroll = self.log.verticalScrollBar()
        scroll.setValue(scroll.maximum())

    def status(self, text: str, busy: bool):
        self._status, self._busy = text, bool(busy)
        self.gear.setEnabled(not busy and not self._voice)
        self.stop.setVisible(busy)
        self.dot.setVisible(not self._configuring)
        self.info.setVisible(not self._configuring)
        color = "#a9b4ff" if busy else "#86e0c8"
        self.dot.setStyleSheet(f"border-radius:3px; background:{color}")
        self.info.setTextFormat(Qt.PlainText)
        available = (91 if self._compact else 162) - (32 if busy else 0)
        self.info.setText(self.info.fontMetrics().elidedText(text, Qt.ElideRight, available))
        self.info.setToolTip(text)

    def level(self, value: float):
        if self._voice:
            self.meter.push(value)

    def voice_state(self, active: bool):
        self._voice = active
        self.gear.setEnabled(not self._busy and not active)
        self.gear.setToolTip("请先停止当前任务和语音输入" if self._busy or active else "连接与权限")
        self.mode.setIcon(_icon("keyboard" if active else "mic"))
        self.mode.setText("文字" if active else "语音")
        self.mode.setToolTip("切换为文字" if active else "切换为语音")
        for item in (self.entry, self.send):
            item.setVisible(not active)
        for item in (self.mute, self.listening, self.meter):
            item.setVisible(active)
        if not active:
            self.meter.samples = [0.0] * 23
        self.bar.setProperty("voice", active)
        self.bar.style().unpolish(self.bar)
        self.bar.style().polish(self.bar)
        self.bar.update()

    def set_settings(self, settings: dict):
        self._settings = settings.copy()

    def show_settings(self):
        if self._busy or self._voice or self._configuring:
            return
        self._compact = False
        self._configuring = True
        self.entry.clearFocus()
        self.error.clear()
        for key, edit in self.fields.items():
            edit.setText(self._settings.get(key, ""))
        self.allow.setChecked(self._settings.get("control_enabled", False))
        self._refresh()
        self.panel.verticalScrollBar().setValue(0)
        self.input_focus_changed.emit(True)

    def _cancel(self):
        for edit in self.fields.values():
            edit.clear()
            edit.clearFocus()
        self._configuring = False
        self._refresh()
        self.input_focus_changed.emit(False)

    def _save(self):
        from .config import UserError, normalized

        try:
            data = normalized(
                {**{k: w.text() for k, w in self.fields.items()}, "control_enabled": self.allow.isChecked()}
            )
            for service in ("fast", "asr"):
                if data[service + "_key"] and not data[service + "_url"]:
                    raise UserError("请填写密钥对应的地址。")
        except UserError as exc:
            self.error.setText(str(exc))
            return
        self._settings = data
        self._cancel()
        self.settings_saved.emit(data)

    def is_editing(self) -> bool:
        return self._configuring or self.entry.hasFocus()

    def _focus_change(self, previous, current):
        if previous is self.entry or current is self.entry:
            self.input_focus_changed.emit(self.is_editing())

    def _handoff(self):
        self.entry.clearFocus()
        # Resign keyboard focus and restore as a non-activating tool window.
        if self.isVisible() and self.isActiveWindow():
            self.hide()
            self.show()

    def _submit(self):
        text = self.entry.text().strip()
        if text:
            self.entry.clear()
            self._handoff()
            self.submitted.emit(text)

    def _toggle_voice(self):
        active = not self._voice
        self._handoff()
        self.voice_state(active)
        self.voice_changed.emit(active)

    def keyPressEvent(self, event):
        if event.key() == Qt.Key_Escape:
            self.stop_requested.emit()
        else:
            super().keyPressEvent(event)

    def closeEvent(self, event):
        self.quit_requested.emit()
        event.accept()

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton and event.position().y() <= 56:
            self._drag = event.globalPosition().toPoint() - self.pos()
        else:
            super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self._drag is not None and event.buttons() & Qt.LeftButton:
            self.move(event.globalPosition().toPoint() - self._drag)
        else:
            super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        self._drag = None

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        rect = QRectF(self.rect()).adjusted(9, 9, -9, -9)
        p.setPen(Qt.NoPen)
        for i in range(8, 0, -1):
            p.setBrush(QColor(0, 0, 15, (9 - i) * 2))
            p.drawRoundedRect(rect.adjusted(-i, -i + 1, i, i + 1), 24 + i, 24 + i)
        path = QPainterPath()
        path.addRoundedRect(rect, 24, 24)
        base = QLinearGradient(rect.topLeft(), rect.bottomRight())
        base.setColorAt(0, QColor("#191f2c"))
        base.setColorAt(0.7, QColor("#131620"))
        base.setColorAt(1, QColor("#181c28"))
        p.fillPath(path, base)
        for x, y, color in ((0, 0.35, "#2424a999"), (0.75, 0, "#257459cf")):
            glow = QRadialGradient(self.width() * x, 18 + y * 170, 210)
            glow.setColorAt(0, QColor(color))
            glow.setColorAt(1, Qt.transparent)
            p.fillPath(path, glow)
        p.setPen(QPen(QColor("#455164"), 1))
        p.setBrush(Qt.NoBrush)
        p.drawPath(path)
