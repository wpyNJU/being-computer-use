"""Being floating control surface. All widgets live on the Qt GUI thread."""

import math
import os

from PySide6.QtCore import QPointF, QRectF, QSize, Qt, Signal
from PySide6.QtGui import (
    QColor,
    QIcon,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QRadialGradient,
)
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from .config import (
    ASR_WS_EXAMPLE, DEFAULTS, UserError, being_asr_id, being_cua_id, normalized, parse_being_link, resolve_asr_model,
)
from .diagnostics import KEEP_TASKS
from .notices import Intervention, Notice, TakeoverBar


_ICONS = {
    "settings": '<circle cx="12" cy="12" r="3"/><path d="M9 4l.6-2h4.8l.6 2 2.2 1.3 2-.5 2.4 4.1-1.5 1.6v3l1.5 1.6-2.4 4.1-2-.5L15 20l-.6 2H9.6L9 20l-2.2-1.3-2 .5-2.4-4.1 1.5-1.6v-3L2.4 8.9l2.4-4.1 2 .5Z"/>',
    "close": '<path d="m6 6 12 12M6 18 18 6"/>',
    "mic": '<rect x="9" y="2" width="6" height="13" rx="3"/><path d="M5 10v1a7 7 0 0 0 14 0v-1m-7 7v4m-3 0h6"/>',
    "keyboard": '<rect x="1" y="5" width="22" height="14" rx="3"/><path d="M5 9h.1M9.5 9h.1m4.8 0h.1m4.4 0h.1M5 12h.1M9.5 12h.1m4.8 0h.1m4.4 0h.1M8 15h8"/>',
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


def _button(name, tip, callback, text="", color="#c2c6d3", size=16):
    b = QPushButton(_icon(name, color), text)
    b.setIconSize(QSize(size, size))
    b.setAccessibleName(tip)
    b.setToolTip(tip)
    b.setFocusPolicy(Qt.NoFocus)
    b.clicked.connect(callback)
    b.setFixedSize(62 if text else 26, 26)
    return b


def _layout(parent, kind=QVBoxLayout, gap=0):
    layout = kind(parent)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setSpacing(gap)
    return layout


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


_STYLE = """
QWidget { color:#eceff9; font-size:13px; }
QFrame, QScrollArea, QLineEdit, QPushButton { border:none; background:transparent; }
QPushButton { border-radius:10px; color:#d1d7e6; }
QPushButton:hover { background:#20ffffff; }
QPushButton:pressed { background:#33ffffff; }
QPushButton#save { background:#b8e7de; color:#122c2e; font-weight:600; }
QLineEdit { color:#f8faff; selection-background-color:#486585; placeholder-text-color:#a9b5ce; }
QDialog { background:#191e2d; }
QPushButton#voice { background:#243c45; border-radius:14px; }
QPushButton#voice:hover { background:#31505c; }
QPushButton#quit:hover { color:#ffb8b8; background:#542d3a; }
QLineEdit[field="true"] { padding:5px 8px; background:#222633; border:1px solid #404655; border-radius:8px; }
QLineEdit[field="true"]:focus { border-color:#8edbcd; }
QComboBox { padding:4px 8px; background:#222633; border:1px solid #404655; border-radius:8px; color:#f8faff; }
QComboBox::drop-down { border:none; width:20px; }
QComboBox QAbstractItemView { background:#222633; color:#f8faff; selection-background-color:#35465d; border:1px solid #404655; }
QScrollBar:vertical { background:transparent; width:5px; margin:0; }
QScrollBar::handle:vertical { background:#48505e; border-radius:2px; min-height:22px; }
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height:0; }
QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical { background:transparent; }
QToolTip { background:#2e3444; color:white; padding:4px; border:0; }
"""


class Overlay(QWidget):
    WIDTH = 324
    HEIGHT = 64

    handled = Signal(int)
    submitted = Signal(str)
    voice_changed = Signal(bool)
    stop_requested = Signal()
    settings_saved = Signal(dict)
    logs_requested = Signal()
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
        self._voice = self._busy = self._configuring = False
        self._pending = None
        self._last_input = ""
        self._goal = ""
        self._status = "就绪"
        self._build_bar()
        self._build_settings()
        self.notice = Notice(self)
        self.takeover = TakeoverBar(self)
        self.intervention = Intervention(self)
        self.intervention.handled.connect(self._handled)
        self.intervention.stop.connect(self.stop_requested.emit)
        self.setFixedSize(self.WIDTH, self.HEIGHT)
        area = self.screen().availableGeometry()
        self.move(area.right() - self.width() - 15, area.top() + 12)
        QApplication.instance().focusChanged.connect(self._focus_change)

    def _build_bar(self):
        row = _layout(self, QHBoxLayout, 3)
        row.setContentsMargins(17, 10, 15, 10)
        self.mode = _button("mic", "切换到语音模式", self._toggle_voice, color="#9ceade", size=17)
        self.mode.setObjectName("voice")
        self.mode.setFixedSize(30, 30)
        row.addWidget(self.mode)
        row.addSpacing(5)
        self.entry = QLineEdit()
        self.entry.setFocusPolicy(Qt.ClickFocus)
        self.entry.setAccessibleName("文字指令")
        self.entry.setPlaceholderText("输入任务或问题…")
        self.entry.setMaxLength(6000)
        self.entry.setMinimumWidth(0)
        self.entry.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.entry.returnPressed.connect(self._submit)
        row.addWidget(self.entry, 1)
        self.meter = _Meter()
        self.listening = QLabel("正在聆听")
        self.listening.setTextFormat(Qt.PlainText)
        self.listening.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.listening.setStyleSheet("color:#b4e8e2; font-size:12px;")
        row.addWidget(self.meter)
        row.addWidget(self.listening, 1)
        self.meter.hide()
        self.listening.hide()
        divider = QFrame()
        divider.setFixedSize(1, 15)
        divider.setStyleSheet("background:#42495c;")
        row.addWidget(divider)
        row.addSpacing(1)
        self.gear = _button("settings", "连接与权限", self.show_settings, size=16)
        self.quit = _button("close", "退出 Being", self.quit_requested.emit)
        self.quit.setObjectName("quit")
        row.addWidget(self.gear)
        row.addWidget(self.quit)

    def _build_settings(self):
        self.settings_window = QDialog(self, Qt.Tool | Qt.WindowStaysOnTopHint | Qt.WindowCloseButtonHint)
        self.settings_window.setWindowTitle("Being · 连接与权限")
        self.settings_window.rejected.connect(self._cancel)
        outer = _layout(self.settings_window)
        outer.setContentsMargins(18, 5, 18, 16)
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
            edit = QLineEdit()
            if name:
                self.fields[name] = edit
            edit.setProperty("field", True)
            edit.setFixedHeight(32)
            edit.setAccessibleName(label)
            edit.setPlaceholderText(label)
            if secret:
                edit.setEchoMode(QLineEdit.Password)
            return edit

        header = QHBoxLayout()
        self.connection_title = QLabel("Being 链接")
        header.addWidget(self.connection_title, 1)
        self.custom_endpoints = QPushButton("自定义接口")
        self.custom_endpoints.setStyleSheet("font-size:12px; color:#a6deea;")
        self.custom_endpoints.setAutoDefault(False)
        self.custom_endpoints.setCheckable(True)
        self.custom_endpoints.toggled.connect(self._set_custom_endpoints)
        header.addWidget(self.custom_endpoints)
        form.addLayout(header)
        self.being_link = field(None, "粘贴完整的 Being 链接（含 token）", True)
        self.being_link.setAccessibleName("Being 链接")
        self.being_link.textChanged.connect(self._preview_being_link)
        form.addWidget(self.being_link)
        self.link_hint = QLabel()
        self.link_hint.setTextFormat(Qt.PlainText)
        self.link_hint.setWordWrap(True)
        self.link_hint.setStyleSheet("color:#acb6c8; font-size:12px")
        form.addWidget(self.link_hint)

        self.custom_fields = QWidget()
        custom = _layout(self.custom_fields, gap=7)
        for service, title, example in (
            ("fast", "执行与规划", "wss://host/ws/cua"),
            ("asr", "语音转写", "WSS 或 HTTPS 转写地址"),
        ):
            custom.addWidget(QLabel(title))
            url = field(service + "_url", example)
            url.setAccessibleName(title + "地址")
            custom.addWidget(url)
            key = field(service + "_key", "API 密钥（可选）", True)
            key.setAccessibleName(title + "密钥")
            custom.addWidget(key)
            url.textEdited.connect(lambda _text, target=key: target.clear())
            custom.addSpacing(4)
        self.asr_model_label = QLabel("转写模型")
        custom.addWidget(self.asr_model_label)
        custom.addWidget(field("asr_model", self.asr_model_label.text()))
        self.fields["asr_url"].textChanged.connect(self._asr_url_changed)
        form.addWidget(self.custom_fields)
        form.addSpacing(4)
        model_row = QHBoxLayout()
        model_row.addWidget(QLabel("执行模型"), 1)
        self.model_combo = QComboBox()
        self.model_combo.setAccessibleName("执行模型")
        self.model_combo.setFixedHeight(28)
        self.model_combo.addItem("qwen4-35b-a3b", "qwen4-35b-a3b")
        self.model_combo.addItem("deepseek-v4.1-flash", "deepseek-v4.1-flash")
        self.model_combo.addItem("qwen4-cua-grpo", "qwen4-cua-grpo")
        model_row.addWidget(self.model_combo)
        form.addLayout(model_row)
        form.addSpacing(3)
        plan_model_row = QHBoxLayout()
        plan_model_row.addWidget(QLabel("规划模型"), 1)
        self.plan_model_combo = QComboBox()
        self.plan_model_combo.setAccessibleName("规划模型")
        self.plan_model_combo.setFixedHeight(28)
        self.plan_model_combo.addItem("qwen4-35b-a3b", "qwen4-35b-a3b")
        self.plan_model_combo.addItem("deepseek-v4.1-flash", "deepseek-v4.1-flash")
        self.plan_model_combo.addItem("qwen4-cua-grpo", "qwen4-cua-grpo")
        plan_model_row.addWidget(self.plan_model_combo)
        form.addLayout(plan_model_row)
        form.addSpacing(3)
        think_row = QHBoxLayout()
        think_row.addWidget(QLabel("规划模型思考"), 1)
        self.thinking = QComboBox()
        self.thinking.setAccessibleName("规划模型思考")
        self.thinking.setFixedHeight(28)
        self.thinking.addItem("关闭", "off")
        self.thinking.addItem("低 (low)", "low")
        think_row.addWidget(self.thinking)
        form.addLayout(think_row)
        form.addSpacing(3)
        res_row = QHBoxLayout()
        res_row.addWidget(QLabel("画面分辨率"), 1)
        self.resolution = QComboBox()
        self.resolution.setAccessibleName("画面分辨率")
        self.resolution.setFixedHeight(28)
        self.resolution.addItem("低 (768p)", "low")
        self.resolution.addItem("中 (960p)", "medium")
        self.resolution.addItem("高 (1280p)", "high")
        res_row.addWidget(self.resolution)
        form.addLayout(res_row)
        form.addSpacing(2)
        self.allow = QCheckBox("允许查看屏幕并控制鼠标和键盘")
        form.addWidget(self.allow)
        note = QLabel(
            "开启后，即使只提问也会发送屏幕画面。音频仅用于语音转写，转写文字交给 Qwen4。密钥存入系统凭证库。"
        )
        note.setWordWrap(True)
        note.setStyleSheet("color:#acb6c8; font-size:12px")
        form.addWidget(note)
        form.addStretch()
        outer.addWidget(self.panel)
        self.actions = QWidget()
        row = _layout(self.actions, QHBoxLayout, 10)
        row.setContentsMargins(0, 10, 0, 0)
        logs = QPushButton("任务日志")
        logs.setToolTip(f"查看最近 {KEEP_TASKS} 次任务的本地日志")
        logs.setStyleSheet("color:#a6deea; font-size:12px;")
        logs.setFixedSize(60, 34)
        logs.setAutoDefault(False)
        logs.clicked.connect(self.logs_requested.emit)
        row.addWidget(logs)
        self.error = QLabel()
        self.error.setWordWrap(True)
        self.error.setStyleSheet("color:#ffb4a8;font-size:12px")
        row.addWidget(self.error, 1)
        for label, callback in (("取消", self._cancel), ("保存", self._save)):
            b = QPushButton(label)
            b.setFixedSize(65, 34)
            b.clicked.connect(callback)
            row.addWidget(b)
        b.setObjectName("save")
        outer.addWidget(self.actions)

    def _set_custom_endpoints(self, custom):
        self.error.clear()
        self.settings_window.setFixedSize(358, min(616 if custom else 422, self.screen().availableGeometry().height() - 45))
        self.connection_title.setText("自定义接口" if custom else "Being 链接")
        self.custom_endpoints.setText("Being 链接" if custom else "自定义接口")
        self.being_link.setText("")
        self.being_link.setVisible(not custom)
        self.link_hint.setVisible(not custom)
        self.custom_fields.setVisible(custom)
        if custom:
            for key, edit in self.fields.items():
                edit.setText(self._settings.get(key, ""))
            self._asr_url_changed(self.fields["asr_url"].text())
        else:
            for edit in self.fields.values():
                edit.setText("")
            self._preview_being_link("")
        self.panel.verticalScrollBar().setValue(0)
        (self.fields["fast_url"] if custom else self.being_link).setFocus()

    def _preview_being_link(self, link):
        self.error.clear()
        if link.strip():
            try:
                being_id, _ = parse_being_link(link)
            except UserError as exc:
                self.link_hint.setText(str(exc))
            else:
                self.link_hint.setText(f"已识别 {being_id} · 保存后用于执行、规划和转写")
            return
        fast = self._settings.get("fast_url", "")
        voice = self._settings.get("asr_url", "")
        being_id = being_cua_id(fast)
        if being_id and being_id == being_asr_id(voice) and self._settings.get("fast_key"):
            self.link_hint.setText(f"当前使用 {being_id} · 执行、规划和转写共用此链接")
        elif being_id or being_asr_id(voice):
            self.link_hint.setText(f"已配置 {being_id or being_asr_id(voice)} · 粘贴完整链接可统一配置")
        elif fast or (voice and voice != ASR_WS_EXAMPLE):
            self.link_hint.setText("当前使用自定义接口，粘贴链接可切换到 Being。")
        else:
            self.link_hint.setText("一个链接即可配置执行、规划和语音转写。")

    def _asr_url_changed(self, url):
        self.error.clear()
        url = url.strip()
        ws = url.startswith(("ws://", "wss://"))
        proxy = url == ASR_WS_EXAMPLE or bool(being_asr_id(url))
        key = self.fields["asr_key"]
        key.setAccessibleName("Being Token" if proxy else "转写密钥")
        key.setPlaceholderText("Being Token（无需填写 Bearer）" if proxy else
                               "豆包纯转写密钥（X-Api-Key）" if ws else "转写 API 密钥（可选）")
        edit = self.fields["asr_model"]
        self.asr_model_label.setText("转写资源 ID" if ws else "转写模型")
        edit.setAccessibleName(self.asr_model_label.text())
        edit.setText(resolve_asr_model(url, edit.text().strip()))

    def message(self, role: str, text: str):
        if not text.strip():
            return
        if role == "user":
            self.notice.hide()
            self._last_input = " ".join(text.splitlines())
            self._update_input()
        else:
            self.notice.present(role, text)

    def _update_input(self):
        last = self._last_input
        hint = "输入任务或问题…" if self.entry.hasFocus() or not last else last
        self.entry.setPlaceholderText(hint)
        self.entry.setAccessibleDescription(self._status)
        self.listening.setText(self.listening.fontMetrics().elidedText(last or "正在聆听", Qt.ElideRight, 104))

    def status(self, text: str, busy: bool):
        self._status, self._busy = text, bool(busy)
        self.gear.setEnabled(not busy and not self._voice and not self._configuring)
        self.gear.setToolTip("请先停止当前任务和语音输入" if busy or self._voice else "连接与权限")
        self._update_input()
        if self.takeover.running and self._pending is None and busy:
            self.activity(text)
        self.update()

    def level(self, value: float):
        if self._voice:
            self.meter.push(value)

    def voice_state(self, active: bool):
        if self._voice != active:
            self._last_input = ""
        self._voice = active
        self.gear.setEnabled(not self._busy and not active and not self._configuring)
        self.mode.setIcon(_icon("keyboard" if active else "mic", "#9ceade"))
        tip = "切换到文字模式" if active else "切换到语音模式"
        self.mode.setToolTip(tip)
        self.mode.setAccessibleName(tip)
        self.entry.setVisible(not active)
        self.listening.setVisible(active)
        self.meter.setVisible(active)
        if not active:
            self.meter.samples = [0.0] * 23
        self._update_input()

    def begin_takeover(self, goal):
        self._goal = " ".join(goal.split())
        self.takeover.start(self._goal)

    def activity(self, text):
        if self.takeover.running and self._pending is None:
            self.takeover.activity(f"{text}  ·  {self._goal}")

    def need_human(self, request_id, reason):
        self._pending = None
        self.takeover.finish()
        self.intervention.hide()
        self.notice.present("human", reason)

    def _handled(self):
        if self._pending is not None:
            request_id, self._pending = self._pending, None
            self._handoff()
            self.handled.emit(request_id)

    def _leave_intervention(self):
        self._pending = None
        self.intervention.hide()
        self.mode.setEnabled(True)
        self.entry.setEnabled(True)
        self.input_focus_changed.emit(self.is_editing())

    def resume(self):
        self._leave_intervention()
        self.takeover.resume()

    def end_takeover(self):
        self._leave_intervention()
        self.takeover.finish()
        self._goal = ""

    def set_settings(self, settings: dict):
        self._settings = settings.copy()

    def show_settings(self):
        if self._busy or self._voice or self._configuring:
            return
        self._configuring = True
        self.entry.clearFocus()
        self.error.clear()
        if self.custom_endpoints.isChecked():
            self.custom_endpoints.setChecked(False)
        else:
            self._set_custom_endpoints(False)
        self.allow.setChecked(self._settings.get("control_enabled", False))
        midx = self.model_combo.findData(self._settings.get("model", DEFAULTS["model"]))
        if midx < 0:
            midx = max(0, self.model_combo.findData(DEFAULTS["model"]))
        self.model_combo.setCurrentIndex(midx)
        pidx = self.plan_model_combo.findData(self._settings.get("plan_model", DEFAULTS["plan_model"]))
        if pidx < 0:
            pidx = max(0, self.plan_model_combo.findData(DEFAULTS["plan_model"]))
        self.plan_model_combo.setCurrentIndex(pidx)
        idx = self.thinking.findData(self._settings.get("thinking", "off"))
        self.thinking.setCurrentIndex(idx if idx >= 0 else 0)
        ridx = self.resolution.findData(self._settings.get("resolution", "high"))
        self.resolution.setCurrentIndex(ridx if ridx >= 0 else 2)
        self.entry.setEnabled(False)
        self.mode.setEnabled(False)
        self.gear.setEnabled(False)
        self.settings_window.show()
        self.settings_window.raise_()
        self.settings_window.activateWindow()
        self.input_focus_changed.emit(True)

    def _cancel(self):
        self.being_link.setText("")
        for edit in self.fields.values():
            edit.setText("")
            edit.clearFocus()
        self._configuring = False
        self.settings_window.hide()
        self.entry.setEnabled(True)
        self.mode.setEnabled(True)
        self.gear.setEnabled(True)
        self.input_focus_changed.emit(False)

    def _save(self):
        try:
            if self.custom_endpoints.isChecked():
                values = {k: w.text() for k, w in self.fields.items()}
            else:
                values = dict(self._settings, being_link=self.being_link.text())
            data = normalized({
                **values,
                "model": self.model_combo.currentData(),
                "plan_model": self.plan_model_combo.currentData(),
                "control_enabled": self.allow.isChecked(),
                "thinking": self.thinking.currentData(),
                "resolution": self.resolution.currentData(),
            })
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
        return self._configuring or self._pending is not None or self.entry.hasFocus() or QApplication.activePopupWidget() is not None

    def _focus_change(self, previous, current):
        if previous is self.entry or current is self.entry:
            self._update_input()
            self.input_focus_changed.emit(self.is_editing())

    def _handoff(self):
        self.entry.clearFocus()
        self.yield_keyboard()
        self.input_focus_changed.emit(self.is_editing())

    def owns_keyboard(self) -> bool:
        # A floating tool may remain Qt's active window after another app takes focus.
        platform = QApplication.platformName()
        if platform == "cocoa":
            from AppKit import NSApplication, NSWorkspace

            front = NSWorkspace.sharedWorkspace().frontmostApplication()
            return (front is None or front.processIdentifier() == os.getpid()
                    or NSApplication.sharedApplication().keyWindow() is not None)
        if platform == "windows":
            import ctypes
            from ctypes import wintypes

            user = ctypes.windll.user32
            user.GetForegroundWindow.restype = wintypes.HWND
            pid = wintypes.DWORD()
            user.GetWindowThreadProcessId(wintypes.HWND(user.GetForegroundWindow()), ctypes.byref(pid))
            return pid.value in (0, os.getpid())
        return self.isActiveWindow()

    def yield_keyboard(self):
        if not self.isVisible() or self.is_editing() or not self.owns_keyboard():
            return
        if QApplication.platformName() == "cocoa":
            from AppKit import NSApplication, NSRunningApplication, NSApplicationActivateIgnoringOtherApps
            import Quartz

            app = NSApplication.sharedApplication()
            window = app.keyWindow()
            if window is not None:
                window.resignKeyWindow()
            pid = os.getpid()
            rows = Quartz.CGWindowListCopyWindowInfo(
                Quartz.kCGWindowListOptionOnScreenOnly | Quartz.kCGWindowListExcludeDesktopElements,
                Quartz.kCGNullWindowID,
            ) or ()
            for row in rows:
                owner_pid = row.get("kCGWindowOwnerPID")
                if isinstance(owner_pid, int) and owner_pid > 0 and owner_pid != pid and row.get("kCGWindowLayer") == 0:
                    target = NSRunningApplication.runningApplicationWithProcessIdentifier_(owner_pid)
                    if target is not None:
                        target.activateWithOptions_(NSApplicationActivateIgnoringOtherApps)
                        break
            if app.isActive():
                app.deactivate()
        else:
            self.hide()
            self.show()

    def avoid_pointer(self, x, y):
        # Relocate only the obstructing window. The rejected action is never replayed.
        if self.is_editing() or self._drag is not None:
            return
        for window in (self, self.notice):
            if window.isVisible() and window.frameGeometry().contains(x, y):
                area = window.screen().availableGeometry()
                left = window.geometry().center().x() > area.center().x()
                new_x = area.left() + 12 if left else area.right() - window.width() - 11
                window.move(new_x, window.y())
                if window.frameGeometry().contains(x, y):
                    top = window.geometry().center().y() > area.center().y()
                    new_y = area.top() + 12 if top else area.bottom() - window.height() - 11
                    window.move(new_x, new_y)

    def _submit(self):
        text = self.entry.text().strip()
        if text:
            self.entry.clear()
            self._last_input = text
            self._handoff()
            self._update_input()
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
        if event.button() == Qt.LeftButton:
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
            p.drawRoundedRect(rect.adjusted(-i, -i + 1, i, i + 1), 18 + i, 18 + i)
        path = QPainterPath()
        path.addRoundedRect(rect, 18, 18)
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
        p.setPen(QPen(QColor("#6aa79f" if self._busy else "#455164"), 1))
        p.setBrush(Qt.NoBrush)
        p.drawPath(path)
