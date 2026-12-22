"""Exercise the floating panel without keyboard hooks, screen capture or a microphone."""

import os
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QLineEdit, QTextEdit

from being_cu.config import DEFAULTS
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

    def test_focus_handoff_and_stop(self):
        events = []
        self.panel.submitted.connect(lambda text: events.append((text, self.panel.is_editing())))
        self.panel.stop_requested.connect(lambda: events.append("stop"))
        self.panel.entry.setText("  读取文件  ")
        QTest.keyClick(self.panel.entry, Qt.Key_Return)
        self.assertEqual(events, [("读取文件", False)])
        self.assertEqual(self.panel.entry.text(), "")
        self.panel.status("正在执行", True)
        self.panel.fold.click()
        self.assertTrue(self.panel.stop.isVisible())
        QTest.keyClick(self.panel, Qt.Key_Escape)
        self.assertEqual(events[-1], "stop")
        self.assertTrue(self.panel.isVisible())

    def test_voice_mode(self):
        signals = []
        self.panel.voice_changed.connect(signals.append)
        self.panel.mode.click()
        self.panel.level(0.7)
        self.assertTrue(self.panel.meter.isVisible())
        self.assertEqual(self.panel.meter.samples[-1], 0.7)
        self.assertFalse(self.panel.entry.isVisible())
        self.panel.mute.click()
        self.assertEqual(signals, [True, False])
        self.assertTrue(self.panel.entry.isVisible())
        self.assertEqual(max(self.panel.meter.samples), 0)

    def test_config(self):
        saved = []
        self.panel.settings_saved.connect(saved.append)
        self.panel.set_settings(dict(DEFAULTS, fast_url="wss://one.test", fast_key="placeholder"))
        self.panel.show_settings()
        self.assertTrue(self.panel.is_editing())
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

    def test_shared_gateway_and_separate_transcription(self):
        saved = []
        self.panel.settings_saved.connect(saved.append)
        self.panel.show_settings()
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

    def test_both_roles_render_plain_text_and_follow_output(self):
        self.panel.message("user", "问候")
        self.panel.message("assistant", "<b>你好</b>")
        self.app.processEvents()
        self.assertEqual(
            [w.toPlainText() for w in self.panel.log.findChildren(QTextEdit)], ["问候", "<b>你好</b>"]
        )
        for i in range(15):
            self.panel.message("assistant", "多行回复 " + str(i))
        for _ in range(3):
            self.app.processEvents()
        scroll = self.panel.log.verticalScrollBar()
        self.assertGreater(scroll.maximum(), 0)
        self.assertEqual(scroll.maximum(), scroll.value())
