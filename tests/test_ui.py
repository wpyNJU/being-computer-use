"""Exercise the floating panel without keyboard hooks, screen capture or a microphone."""

import os
import threading
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QLineEdit, QPushButton

from being_cu.config import ASR_WS_EXAMPLE, DEFAULTS
from being_cu.__main__ import Bridge
from being_cu.ui import Overlay


class OverlayTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.panel = Overlay(DEFAULTS)
        self.panel.show()
        self.app.processEvents()

    def tearDown(self):
        self.panel.close()
        self.panel.deleteLater()
        self.app.processEvents()

    def test_only_voice_input_settings_quit_and_separate_settings(self):
        panel = self.panel
        initial = panel.size()
        self.assertLessEqual(panel.width(), 326)
        self.assertLessEqual(panel.height(), 64)
        buttons = [w for w in panel.findChildren(QPushButton) if w.isVisible()]
        self.assertEqual(buttons, [panel.mode, panel.gear, panel.quit])
        self.assertLess(panel.mode.x(), panel.entry.x())
        self.assertLess(panel.entry.x(), panel.gear.x())
        self.assertLess(panel.gear.x(), panel.quit.x())
        self.assertGreater(panel.entry.width(), 155)
        panel.mode.click()
        self.app.processEvents()
        self.assertTrue(panel.meter.isVisible())
        panel.mode.click()
        panel.gear.click()
        self.assertTrue(panel.is_editing())
        self.assertTrue(panel.settings_window.isWindow())
        self.assertTrue(panel.settings_window.isVisible())
        self.assertEqual(panel.size(), initial)
        panel.settings_window.reject()
        self.assertFalse(panel.is_editing())
        self.assertTrue(panel.entry.isEnabled())
        self.assertEqual(panel.size(), initial)

    def test_one_reply_replaces_previous_and_dismisses(self):
        panel = self.panel
        initial = panel.size()
        panel.message("user", "读文档")
        self.assertEqual(panel.entry.placeholderText(), "读文档")
        self.assertFalse(panel.notice.isVisible())
        panel.message("assistant", "<b>你好</b>")
        self.assertEqual(panel.notice.body.toPlainText(), "<b>你好</b>")
        self.assertTrue(panel.notice.isWindow())
        panel.message("system", "消息" * 500 + "W" * 120)
        self.app.processEvents()
        self.assertTrue(panel.notice.isVisible())
        self.assertNotIn("你好", panel.notice.body.toPlainText())
        self.assertGreater(panel.notice.body.verticalScrollBar().maximum(), 0)
        self.assertEqual(panel.notice.body.horizontalScrollBar().maximum(), 0)
        QTest.mouseClick(panel.notice.body.viewport(), Qt.LeftButton)
        self.assertFalse(panel.notice.isVisible())
        self.assertEqual(panel.size(), initial)
        panel.message("assistant", "完成")
        QTest.mouseClick(panel.notice.title, Qt.LeftButton)
        self.assertFalse(panel.notice.isVisible())

    def test_active_tool_is_not_editing_and_boundaries_follow_separate_windows(self):
        panel = self.panel
        with patch.object(panel, "isActiveWindow", return_value=True), patch.object(
            panel, "owns_keyboard", return_value=True
        ):
            bridge = Bridge(panel, None, DEFAULTS.copy())
            try:
                desktop = bridge.runtime.device.desktop
                panel.entry.clearFocus()
                bridge.update_bounds()
                self.assertFalse(desktop.focused)
                self.assertTrue(desktop.owns_keyboard)
                panel.message("assistant", "刚才的结果")
                panel.begin_takeover("检查页面")
                self.app.processEvents()
                bridge.update_bounds()
                reply = panel.notice.frameGeometry()
                self.assertIn(reply.getRect(), desktop.other_rects)
                self.assertEqual(desktop.passive_rect, panel.takeover.frameGeometry().getRect())
                self.assertNotIn(desktop.passive_rect, desktop.other_rects)
                pos = panel.pos()
                bridge.display("avoid", (reply.center().x(), reply.center().y()))
                self.assertFalse(panel.notice.geometry().contains(reply.center()))
                self.assertEqual(pos, panel.pos())
                panel.end_takeover()
                panel.show_settings()
                bridge.update_bounds()
                self.assertTrue(desktop.focused)
            finally:
                bridge.shutdown()

    def test_takeover_clock_and_explicit_intervention(self):
        panel = self.panel
        events = []
        panel.handled.connect(events.append)
        panel.stop_requested.connect(lambda: events.append("stop"))
        panel.begin_takeover("打开网页")
        panel.activity("点击")
        bar = panel.takeover
        self.assertTrue(bar.isVisible())
        self.assertTrue(bar.windowFlags() & Qt.WindowTransparentForInput)
        self.assertIn("点击", bar.label.text())
        self.assertIn("打开网页", bar.label.text())
        self.assertLessEqual(abs(bar.geometry().center().x() - self.app.primaryScreen().availableGeometry().center().x()), 1)
        bar._started -= 65
        bar._tick()
        self.assertEqual(bar.clock.text(), "01:05")
        panel.need_human(42, "请登录")
        self.assertFalse(bar.isVisible())
        self.assertFalse(bar.timer.isActive())
        self.assertTrue(panel.intervention.isVisible())
        self.assertFalse(panel.entry.isEnabled())
        QTest.keyClick(panel.intervention, Qt.Key_Return)
        self.assertEqual(events, [])
        panel.intervention.handled_button.click()
        self.assertEqual(events, [42])
        panel.resume()
        self.assertTrue(panel.entry.isEnabled())
        self.assertTrue(bar.isVisible())
        self.assertEqual(bar.clock.text(), "01:05")
        panel.need_human(43, "请核实")
        panel.intervention.stop_button.click()
        panel.end_takeover()
        self.assertEqual(events, [42, "stop"])
        self.assertFalse(bar.timer.isActive())
        self.assertFalse(panel.intervention.isVisible())

    def test_focus_handoff_and_stop(self):
        events = []
        self.panel.submitted.connect(lambda text: events.append((text, self.panel.is_editing())))
        self.panel.stop_requested.connect(lambda: events.append("stop"))
        self.panel.entry.setText("  读取文件  ")
        QTest.keyClick(self.panel.entry, Qt.Key_Return)
        self.assertEqual(events, [("读取文件", False)])
        self.assertEqual(self.panel.entry.text(), "")
        self.panel.status("正在执行", True)
        self.assertEqual(self.panel.entry.placeholderText(), "读取文件")
        self.assertFalse(self.panel.gear.isEnabled())
        QTest.keyClick(self.panel, Qt.Key_Escape)
        self.assertEqual(events[-1], "stop")
        self.assertTrue(self.panel.isVisible())

    def test_enter_with_control_enabled_keeps_text_and_permission_error_visible(self):
        settings = dict(DEFAULTS, fast_url="ws://127.0.0.1:8790/ws/cua", control_enabled=True)
        threads = []
        listener = MagicMock(IS_TRUSTED=False)
        with patch("being_cu.runtime.platform.system", return_value="Windows"), patch(
            "being_cu.runtime.install_escape", return_value=listener
        ), patch(
            "being_cu.desktop.Desktop.prepare_input",
            side_effect=lambda: threads.append(threading.current_thread()),
        ), patch("being_cu.desktop.Desktop.capture") as capture, patch("being_cu.runtime.Wire.connect") as connect:
            connect.return_value.__aenter__.return_value.plan = AsyncMock(return_value={"intent": "task"})
            bridge = Bridge(self.panel, None, settings)
            try:
                self.panel.entry.setText("回车测试")
                QTest.keyClick(self.panel.entry, Qt.Key_Return)
                for _ in range(100):
                    QTest.qWait(20)
                    if self.panel.notice.isVisible():
                        break
                self.assertEqual(threads, [threading.main_thread()])
                self.assertTrue(self.panel.isVisible())
                self.assertEqual(self.panel.entry.placeholderText(), "回车测试")
                self.assertIn("输入监控", self.panel.notice.body.toPlainText())
                capture.assert_not_called()
            finally:
                bridge.shutdown()

    def test_enter_hands_off_keys_then_shows_only_current_reply(self):
        settings = dict(DEFAULTS, fast_url="ws://127.0.0.1:8790/ws/cua", control_enabled=True)
        owner = [True]
        posted = []
        listener = MagicMock(IS_TRUSTED=True, failure=None)
        panel = self.panel

        async def run(runner):
            # Simulate a delayed native focus handoff even after Return cleared the field.
            result = await runner.device("execute", {"action": "hotkey", "keys": "e"})
            if not result["ok"]:
                return result["error"]
            await runner.on_human("等你处理")
            return "验收完成"

        def yield_to_target():
            if panel.takeover.running:
                owner[0] = False

        with patch.object(panel, "isActiveWindow", return_value=True), patch.object(
            panel, "owns_keyboard", side_effect=lambda: owner[0]
        ), patch.object(panel, "yield_keyboard", side_effect=yield_to_target), patch(
            "being_cu.runtime.validate_desktop_access"
        ), patch("being_cu.runtime.install_escape", return_value=listener), patch(
            "being_cu.desktop.Desktop.prepare_input"
        ), patch("being_cu.desktop.Desktop.capture", return_value=(b"test", 800, 600)), patch(
            "being_cu.runtime.Run.execute", new=run
        ), patch("being_cu.runtime.Wire.connect") as connect:
            connect.return_value.__aenter__.return_value.plan = AsyncMock(
                return_value={"intent": "task", "goal": "检查", "reply": "准备操作"}
            )
            bridge = Bridge(panel, None, settings)
            try:
                desktop = bridge.runtime.device.desktop
                desktop._keyboard = MagicMock()
                desktop._keyboard.press.side_effect = lambda k: posted.append((k, owner[0]))
                panel.entry.setFocus()
                panel.entry.setText("检查")
                QTest.keyClick(panel.entry, Qt.Key_Return)
                for _ in range(100):
                    QTest.qWait(15)
                    if panel.intervention.isVisible():
                        break
                self.assertTrue(panel.intervention.isVisible())
                self.assertEqual(posted, [("e", False)])
                self.assertFalse(panel.notice.isVisible())
                self.assertFalse(desktop.held_keys)
                panel.intervention.handled_button.click()
                for _ in range(100):
                    QTest.qWait(15)
                    if not panel.takeover.running and panel.notice.isVisible():
                        break
                self.assertEqual(panel.notice.body.toPlainText(), "验收完成")
                self.assertFalse(panel.takeover.running)
                self.assertEqual(len(posted), 1)
            finally:
                bridge.shutdown()

    def test_voice_mode(self):
        signals = []
        self.panel.voice_changed.connect(signals.append)
        self.panel.mode.click()
        self.panel.level(0.7)
        self.assertTrue(self.panel.meter.isVisible())
        self.assertEqual(self.panel.meter.samples[-1], 0.7)
        self.assertFalse(self.panel.entry.isVisible())
        self.panel.message("user", "语音内容")
        self.assertEqual(self.panel.listening.text(), "语音内容")
        self.panel.mode.click()
        self.assertEqual(signals, [True, False])
        self.assertTrue(self.panel.entry.isVisible())
        self.assertEqual(max(self.panel.meter.samples), 0)

    def test_config(self):
        saved = []
        self.panel.settings_saved.connect(saved.append)
        self.panel.set_settings(dict(DEFAULTS, fast_url="wss://one.test", fast_key="placeholder"))
        self.panel.show_settings()
        self.assertTrue(self.panel.is_editing())
        self.panel.custom_endpoints.click()
        key = self.panel.fields["fast_key"]
        self.assertEqual(key.echoMode(), QLineEdit.Password)
        url = self.panel.fields["fast_url"]
        url.selectAll()
        QTest.keyClicks(url, "ws://two.test")
        self.assertEqual(key.text(), "")
        self.panel._save()
        self.assertFalse(saved)
        self.assertTrue(self.panel.error.text())
        url.setText("wss://two.test")
        self.panel._save()
        self.assertEqual(saved[0]["fast_url"], "wss://two.test")
        self.assertFalse(self.panel.is_editing())

    def test_transcription_protocol_switch_preserves_custom_model_and_clears_key(self):
        panel = self.panel
        panel.set_settings(dict(DEFAULTS, asr_url="https://example.test/speech", asr_key="placeholder"))
        saved = []
        panel.settings_saved.connect(saved.append)
        panel.show_settings()
        panel.custom_endpoints.click()
        fields = panel.fields
        url, model = fields["asr_url"], fields["asr_model"]
        self.assertEqual(model.text(), "whisper-1")
        url.selectAll()
        QTest.keyClicks(url, "wss://example.test/live")
        self.assertEqual(model.text(), "volc.seedasr.sauc.duration")
        self.assertIn("X-Api-Key", fields["asr_key"].placeholderText())
        self.assertIn("资源 ID", model.accessibleName())
        self.assertEqual(fields["asr_key"].text(), "")
        url.setText("https://example.test/speech")
        self.assertEqual(model.text(), "whisper-1")
        self.assertNotIn("X-Api-Key", fields["asr_key"].placeholderText())
        model.setText("custom-v2")
        url.selectAll()
        QTest.keyClicks(url, "ws://localhost:8080/live")
        self.assertEqual(model.text(), "custom-v2")
        panel._save()
        self.assertEqual(saved[0]["asr_model"], "custom-v2")
        self.assertEqual(saved[0]["asr_key"], "")

    def test_being_link_replaces_custom_asr_only_on_save(self):
        panel = self.panel
        panel.set_settings(dict(DEFAULTS, asr_url="wss://example.test/proxy", asr_key="placeholder",
                                asr_model="1.2.6.1"))
        saved = []
        panel.settings_saved.connect(saved.append)
        panel.show_settings()
        fields = panel.fields
        self.assertTrue(panel.being_link.isVisible())
        self.assertFalse(fields["fast_url"].isVisible())
        self.assertFalse(fields["fast_key"].isVisible())
        self.assertFalse(fields["asr_url"].isVisible())
        self.assertFalse(fields["asr_key"].isVisible())
        self.assertEqual(panel.being_link.echoMode(), QLineEdit.Password)
        panel.custom_endpoints.click()
        self.assertTrue(fields["asr_url"].isVisible())
        self.assertFalse(panel.being_link.isVisible())
        self.assertEqual(fields["asr_model"].text(), "volc.seedasr.sauc.duration")
        self.assertEqual(fields["asr_url"].text(), "wss://example.test/proxy")
        self.assertEqual(fields["asr_key"].text(), "placeholder")
        fields["asr_url"].setText("wss://example.test/v1/realtime/dialogue")
        panel._save()
        self.assertIn("全双工", panel.error.text())
        self.assertTrue(panel.is_editing())
        panel.custom_endpoints.click()
        panel.being_link.setText("https://echo.example/demo_1/?token=test-only-proxy-token&relay_secret=relay-value")
        self.assertIn("demo_1", panel.link_hint.text())
        self.assertNotIn("test-only-proxy-token", panel.link_hint.text())
        self.assertNotIn("test-only-proxy-token", panel.being_link.displayText())
        self.assertEqual(saved, [])
        panel._save()
        self.assertEqual(saved[0]["asr_url"], ASR_WS_EXAMPLE.format(being_id="demo_1"))
        self.assertEqual(saved[0]["asr_key"], "test-only-proxy-token")
        self.assertEqual(saved[0]["fast_url"], "wss://101.132.86.87/skydive/demo_1/cua/ws/cua")
        self.assertEqual(saved[0]["fast_key"], saved[0]["asr_key"])
        self.assertNotIn("being_link", saved[0])
        self.assertNotIn("relay-value", str(saved))
        self.assertEqual(panel.being_link.text(), "")

    def test_invalid_or_cancelled_link_preserves_settings(self):
        panel = self.panel
        saved = []
        panel.settings_saved.connect(saved.append)
        original = dict(DEFAULTS, asr_url=ASR_WS_EXAMPLE.format(being_id="alice"), asr_key="old-token")
        panel.set_settings(original)
        panel.show_settings()
        self.assertIn("alice", panel.link_hint.text())
        self.assertEqual(panel.being_link.text(), "")
        panel.being_link.setText("https://echo.example/bob/?token=bad%26token")
        panel._save()
        self.assertFalse(saved)
        self.assertTrue(panel.error.text())
        self.assertNotIn("bad", panel.error.text())
        panel.being_link.setText("https://echo.example/bob?token=another-proxy-token")
        panel._cancel()
        self.assertEqual(panel.being_link.text(), "")
        self.assertFalse(saved)
        panel.show_settings()
        panel._save()
        self.assertEqual(saved, [original])

    def test_switching_to_custom_never_sends_pasted_token_to_another_endpoint(self):
        panel = self.panel
        saved = []
        panel.settings_saved.connect(saved.append)
        panel.show_settings()
        panel.being_link.setText("https://echo.example/alice/?token=test-only-proxy-token")
        panel.custom_endpoints.click()
        self.assertEqual(panel.being_link.text(), "")
        url = panel.fields["asr_url"]
        url.selectAll()
        QTest.keyClicks(url, "wss://example.test/asr")
        panel._save()
        self.assertEqual(saved[0]["asr_url"], "wss://example.test/asr")
        self.assertEqual(saved[0]["asr_key"], "")

    def test_shared_gateway_and_separate_transcription(self):
        saved = []
        self.panel.settings_saved.connect(saved.append)
        self.panel.show_settings()
        self.panel.custom_endpoints.click()
        fields = self.panel.fields
        self.assertEqual(set(fields), {"fast_url", "fast_key", "asr_url", "asr_key", "model", "asr_model"})
        gateway = "wss://one.test/ws/cua"
        asr = "http://127.0.0.1:8001/v1/audio/transcriptions"
        fields["fast_url"].setText(gateway)
        fields["fast_key"].setText("gateway-key")
        fields["asr_url"].setText("http://two.test/v1/audio/transcriptions")
        fields["asr_key"].setText("transcription-key")
        self.panel._save()
        self.assertFalse(saved)
        self.assertTrue(self.panel.error.text())
        fields["asr_url"].selectAll()
        QTest.keyClicks(fields["asr_url"], asr)
        self.assertEqual(fields["asr_key"].text(), "")
        self.assertEqual(fields["fast_key"].text(), "gateway-key")
        self.panel._save()
        self.assertEqual(saved[0]["fast_url"], gateway)
        self.assertEqual(saved[0]["asr_url"], asr)
