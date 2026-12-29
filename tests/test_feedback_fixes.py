"""Regression tests for headless lazy Qt import and Feishu feedback fixes."""

import asyncio
import importlib
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from being_cu.brain import BASE, INTENT, PLAN, SCENE
from being_cu.config import DEFAULTS, MODEL_CHOICES, PLAN_MODEL_CHOICES, normalized
from being_cu.runtime import Conversation


class FeedbackFixesTests(unittest.IsolatedAsyncioTestCase):
    def test_main_does_not_require_pyside6_for_headless(self):
        # Reloading being_cu.__main__ without PySide6 available must succeed for --headless.
        saved_main = sys.modules.pop("being_cu.__main__", None)
        saved_bar = sys.modules.pop("being_cu.shells.bar", None)
        saved_qt = {k: sys.modules.pop(k) for k in list(sys.modules) if k == "PySide6" or k.startswith("PySide6.")}
        try:
            sys.modules["PySide6"] = None  # Simulate missing PySide6 in headless Linux sandbox
            mod = importlib.import_module("being_cu.__main__")
            args = mod._parse_args(["--headless", "--ipc-port", "18765"])
            self.assertTrue(args.headless)
            self.assertEqual(args.ipc_port, 18765)
            with self.assertRaises(AttributeError):
                getattr(mod, "NotARealExport")
        finally:
            sys.modules.pop("PySide6", None)
            sys.modules.pop("being_cu.__main__", None)
            sys.modules.update(saved_qt)
            if saved_bar is not None:
                sys.modules["being_cu.shells.bar"] = saved_bar
            if saved_main is not None:
                sys.modules["being_cu.__main__"] = saved_main

    def test_prompts_restrict_playing_to_games_and_enforce_boundaries(self):
        self.assertIn("仅限电子游戏", SCENE)
        self.assertIn("PPT/WPS 放映", SCENE)
        self.assertIn("审批/报销/表单", BASE)
        self.assertIn("下载或安装软件", BASE)
        self.assertIn("用户已手动停止并取消上一个任务", INTENT)
        self.assertIn("不要安装下载", INTENT)
        self.assertIn("严禁写成“桌面可见”", INTENT)
        self.assertIn("win+down", SCENE)
        self.assertIn("审批/报销/表单提交", PLAN)

    async def test_stop_records_cancel_boundary_without_erasing_memory(self):
        wire = SimpleNamespace(config={"control_enabled": False})
        device = AsyncMock(return_value={"ok": True})
        device.cancelled = SimpleNamespace(set=lambda: None, clear=lambda: None, is_set=lambda: False)
        events = []
        chat = Conversation(wire, device, lambda *a: events.append(a))
        chat.history.append({"role": "user", "text": "打开图片并裁剪"})
        chat.history.append({"role": "assistant", "text": "好的，正在裁剪图片。"})

        # Simulate an active running turn interrupted by user pressing Stop
        chat.turn = asyncio.create_task(asyncio.sleep(10))
        chat.stop(keep_voice=True)
        await chat.release_task
        with self.assertRaises(asyncio.CancelledError):
            await chat.turn

        self.assertEqual(len(chat.history), 3)
        self.assertEqual(chat.history[0]["text"], "打开图片并裁剪")
        self.assertEqual(chat.history[-1]["role"], "system")
        self.assertIn("用户已手动停止并取消上一个任务", chat.history[-1]["text"])

        # Stopping again while idle must NOT spam duplicate markers
        chat.stop(keep_voice=True)
        await chat.release_task
        self.assertEqual(len(chat.history), 3)

    def test_external_terra_model_removed_from_choices_and_normalized(self):
        self.assertNotIn("gpt-6.1-terra", MODEL_CHOICES)
        self.assertNotIn("gpt-6.1-terra", PLAN_MODEL_CHOICES)
        cfg = normalized({"model": "gpt-6.1-terra", "plan_model": "gpt-6.1-terra"})
        self.assertEqual(cfg["model"], DEFAULTS["model"])
        self.assertEqual(cfg["plan_model"], DEFAULTS["plan_model"])


if __name__ == "__main__":
    unittest.main()
