"""Tests for the UI-agnostic Engine, pluggable shell registry, and localhost WebSocket IPC."""

from __future__ import annotations

import asyncio
import json
import unittest
from unittest.mock import patch

import aiohttp

from being_cu.config import DEFAULTS
from being_cu.engine import Engine, WindowBounds, public_settings
from being_cu.ipc import IPCServer
from being_cu.shells import available_shells, load_shell


class EngineAndIPCTests(unittest.IsolatedAsyncioTestCase):
    def test_public_settings_strips_secrets(self):
        cfg = {**DEFAULTS, "fast_key": "secret-fast", "asr_key": "secret-asr", "being_link": "https://x/?token=abc"}
        pub = public_settings(cfg)
        self.assertNotIn("fast_key", pub)
        self.assertNotIn("asr_key", pub)
        self.assertNotIn("being_link", pub)
        self.assertEqual(pub["model"], DEFAULTS["model"])
        self.assertEqual(pub["resolution"], DEFAULTS["resolution"])

    def test_shell_registry_exposes_bar_and_orb(self):
        shells = available_shells()
        self.assertIn("bar", shells)
        self.assertIn("orb", shells)
        self.assertTrue(callable(load_shell("bar")))
        self.assertTrue(callable(load_shell("orb")))
        with self.assertRaises(ValueError):
            load_shell("nonexistent")

    def test_engine_update_bounds_and_event_dispatch(self):
        engine = Engine(None, DEFAULTS.copy(), auto_voice=False)
        self.addCleanup(engine.shutdown)
        events = []
        unsub = engine.subscribe(events.append)
        engine._on_runtime_event("status", "运行中", True)
        engine._on_keys("Cmd+W", True)
        engine.update_bounds(WindowBounds(focused=True, owns_keyboard=True, blocked_rect=(10, 20, 100, 40)))
        unsub()
        engine._on_runtime_event("status", "ignored", False)

        self.assertEqual(events[0], {"type": "status", "text": "运行中", "busy": True})
        self.assertEqual(events[1], {"type": "keys", "label": "Cmd+W", "active": True})
        self.assertEqual(len(events), 2)
        desktop = engine.runtime.device.desktop
        self.assertTrue(desktop.focused)
        self.assertTrue(desktop.owns_keyboard)
        self.assertEqual(desktop.blocked_rect, (10, 20, 100, 40))

    async def test_ipc_requires_token_and_relays_commands_and_events(self):
        cfg = {**DEFAULTS, "fast_key": "top-secret"}
        engine = Engine(None, cfg, auto_voice=False)
        self.addCleanup(engine.shutdown)
        server = IPCServer(engine, port=0, token="unit-test-token")
        url = await server.start()
        self.addAsyncCleanup(server.stop)

        with self.assertRaises(ValueError):
            IPCServer(engine, host="0.0.0.0")

        async with aiohttp.ClientSession() as session:
            # Unauthorized connection must be rejected with 401.
            async with session.get(f"http://127.0.0.1:{server.bound_port}/ws?token=wrong") as resp:
                self.assertEqual(resp.status, 401)

            # Authorized WebSocket receives hello, handles commands, and streams events.
            async with session.ws_connect(url) as ws:
                hello = await ws.receive_json(timeout=2)
                self.assertEqual(hello["type"], "hello")
                self.assertNotIn("fast_key", hello["settings"])

                await ws.send_json({"id": 1, "command": "update_bounds", "focused": True, "blocked_rect": [1, 2, 3, 4]})
                ack = await ws.receive_json(timeout=2)
                self.assertEqual(ack, {"type": "ack", "id": 1, "ok": True})
                self.assertTrue(engine.runtime.device.desktop.focused)
                self.assertEqual(engine.runtime.device.desktop.blocked_rect, (1, 2, 3, 4))

                with patch.object(engine.runtime, "send") as send_mock:
                    await ws.send_json({"id": 2, "command": "submit", "text": "打开浏览器"})
                    ack2 = await ws.receive_json(timeout=2)
                    self.assertEqual(ack2, {"type": "ack", "id": 2, "ok": True})
                    send_mock.assert_called_once_with("submit", "打开浏览器")

                engine._on_runtime_event("activity", "点击")
                ev = await ws.receive_json(timeout=2)
                self.assertEqual(ev, {"type": "activity", "text": "点击"})

    async def test_link_uses_separate_execution_and_planning_models(self):
        from unittest.mock import AsyncMock
        from being_cu.wire import Link

        ws = AsyncMock()
        link = Link(ws, "qwen4-35b-a3b", thinking="off", plan_model="deepseek-v4.1-flash")

        async def reply(payload):
            link._route({"type": "plan_result", "request_id": payload["request_id"], "result": {"decision": "continue"}})

        ws.send_json.side_effect = reply
        result = await link.plan("plan", "sys", {"goal": "test"})
        self.assertEqual(result, {"decision": "continue"})
        self.assertEqual(link.model, "qwen4-35b-a3b")
        self.assertEqual(ws.send_json.await_args.args[0]["model"], "deepseek-v4.1-flash")


if __name__ == "__main__":
    unittest.main()
