"""Full client/gateway round trips with fake model and desktop, no private inputs."""

import asyncio
import io
import json
import os
import struct
import threading
import wave
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

from aiohttp import web
from aiohttp.test_utils import TestServer
from PIL import Image

from being_cu.asr import Transcriber
from being_cu.brain import INTENT, PLAN, REVIEW, ZOOM, Run, Scene, map_action
from being_cu.config import DEFAULTS, Preferences, UserError, normalized
from being_cu.runtime import Conversation
from being_cu.voice import Segments, to_wav
from being_cu.wire import Wire, session
from gateway.server import Config, make_app


class Device:
    def __init__(self):
        self.cancelled = threading.Event()
        self.events = []
        self.armed = False
        data = io.BytesIO()
        Image.new("RGB", (16, 8)).save(data, "JPEG")
        self.frame = data.getvalue(), 1200, 600

    async def __call__(self, method, *args):
        self.events.append((method, args))
        if method == "capture":
            assert self.armed
            return self.frame
        if method == "execute":
            assert not self.cancelled.is_set()
            return {"ok": True, "held_keys": []}

    async def arm(self):
        self.armed = True

    async def watch(self):
        await asyncio.Future()

    async def close(self):
        await self("release")


class Flow(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.messages = []
        self.calls = []
        self.sockets = []
        self.actions = []
        self.reviews = []
        self.intent = {"intent": "task", "goal": "检查页面", "success": "项目出现", "reply": "正在检查"}
        self.device = Device()
        self.triggers = asyncio.Queue()
        self.barrier = asyncio.Event()
        self.barrier.set()

        async def model(req):
            data = await req.json()
            self.assertEqual(data["model"], "qwen4-35b-a3b")
            self.assertIs(data["chat_template_kwargs"]["enable_thinking"], False)
            prompt = data["messages"][0]["content"]
            self.calls.append(data)
            self.triggers.put_nowait(prompt)
            await self.barrier.wait()
            if prompt == INTENT:
                ret = self.intent
            elif prompt == REVIEW:
                ret = self.reviews.pop(0)
            elif prompt == ZOOM:
                ret = {"detail": "已读取"}
            elif prompt == PLAN:
                ret = {"decision": "continue", "scene": "desktop"}
            else:
                ret = self.actions.pop(0)
            return web.json_response({"choices": [{"message": {"content": json.dumps(ret)}}]})

        async def asr(req):
            self.assertEqual(req.headers["Authorization"], "Bearer speech")
            fields = await req.post()
            self.assertEqual(fields["model"], "local-asr")
            with wave.open(fields["file"].file, "rb") as audio:
                self.assertEqual((audio.getframerate(), audio.getnchannels()), (16000, 1))
            return web.json_response({"text": "现在几点"})

        api = web.Application()
        api.router.add_post("/v1/chat/completions", model)
        api.router.add_post("/speech", asr)
        upstream = TestServer(api)
        await upstream.start_server()
        self.addAsyncCleanup(upstream.close)

        @web.middleware
        async def count(request, handler):
            self.sockets.append(request.path)
            return await handler(request)

        server = make_app(Config("fake", str(upstream.make_url("/v1"))))
        server.middlewares.append(count)
        self.gateway = TestServer(server)
        await self.gateway.start_server()
        self.addAsyncCleanup(self.gateway.close)
        config = dict(
            DEFAULTS,
            fast_url=str(self.gateway.make_url("/ws/cua")).replace("http:", "ws:"),
            fast_key="fake",
            control_enabled=True,
            asr_url=str(upstream.make_url("/speech")),
            asr_key="speech",
            asr_model="local-asr",
        )
        http = await self.enterAsyncContext(session())
        self.wire = Wire(http, config)
        self.chat = Conversation(self.wire, self.device, lambda *args: self.messages.append(args))
        self.addAsyncCleanup(self.chat.close)
        self.addCleanup(self.barrier.set)

    async def test_task_reject_retry_verified_on_one_socket(self):
        self.actions = [
            {"action": "zoom", "x": 500, "y": 500},
            {"action": "done", "summary": "误判"},
            {"action": "click", "x": 300, "y": 200},
            {"action": "done", "summary": "好了"},
        ]
        self.reviews = [
            {"decision": "replan", "directive": "还需点击"},
            {"decision": "done", "evidence": "已显示", "reply": "验收完成"},
        ]
        self.chat.submit("检查一下")
        await asyncio.wait_for(self.chat.turn, 5)
        self.assertEqual(self.sockets, ["/ws/cua"])
        self.assertIn(("message", "assistant", "验收完成"), self.messages)
        self.assertNotIn(("message", "assistant", "误判"), self.messages)
        self.assertEqual(sum(m == "execute" for m, _ in self.device.events), 1)
        self.assertEqual(sum(m == "capture" and a[0] == 1440 for m, a in self.device.events), 3)
        self.assertEqual(self.device.events[-1][0], "release")

    async def test_direct_voice_to_qwen_without_screen(self):
        self.wire.config["control_enabled"] = False
        self.intent = {"intent": "chat", "reply": "可以听到"}
        transcript = await Transcriber(self.wire.http, self.wire.config).transcribe(
            to_wav(bytes(9600), 48000)
        )
        self.assertFalse(self.sockets)
        self.chat.submit(transcript, True)
        await self.chat.turn
        self.assertIn(("message", "user", "现在几点"), self.messages)
        self.assertIn(("message", "assistant", "可以听到"), self.messages)
        self.assertEqual(len(self.calls[0]["messages"][1]["content"]), 1)
        self.assertNotIn("audio", json.dumps(self.calls))
        self.assertFalse(self.device.armed)

    async def test_stop_during_intent(self):
        self.barrier.clear()
        self.chat.submit("打开窗口")
        await asyncio.wait_for(self.triggers.get(), 2)
        self.chat.stop()
        self.barrier.set()
        await asyncio.gather(self.chat.turn, return_exceptions=True)
        self.assertNotIn("execute", [m for m, _ in self.device.events])
        self.assertTrue(self.device.cancelled.is_set())

    async def test_missing_evidence_fails_closed(self):
        self.actions = [{"action": "done"}]
        self.reviews = [{"decision": "done", "evidence": "", "reply": "误判"}]
        self.chat.submit("检查")
        await self.chat.turn
        self.assertTrue(any("未通过最终验收" in str(e) for e in self.messages))

    async def test_screen_control_opt_in(self):
        self.wire.config["control_enabled"] = False
        self.chat.submit("检查")
        await self.chat.turn
        self.assertEqual([m for m, _ in self.device.events], ["release"])
        self.assertTrue(any("桌面控制未开启" in str(e) for e in self.messages))

    async def test_stale_and_duplicate(self):
        run = Run(self.wire, self.device, lambda *a: None, "测试", {})
        ws = AsyncMock()
        seen = []
        event = dict(type="action", frame_seq=10, seq=10, action={"action": "click", "x": 10, "y": 10})
        for reason in ("stale_frame", "duplicate"):
            await run._action(ws, event, seen)
            self.assertEqual(ws.send_json.await_args.args[0]["effect"], reason)
        self.assertEqual(self.device.events, [])


class LocalTests(IsolatedAsyncioTestCase):
    def test_voice_segmentation(self):
        detector = Segments()
        parts = [
            detector.push(struct.pack("<320h", *([v] * 320))) for v in [0] * 20 + [1000] * 15 + [0] * 30
        ]
        self.assertEqual(len([p for p in parts if p]), 1)
        self.assertEqual(len(to_wav(bytes(88200), 44100)), 32044)

    def test_modes_and_loading(self):
        scene = Scene()
        self.assertTrue(
            scene.observe(
                dict(scene="playing", confidence=0.95, evidence="ready", game_crop=[0, 0, 500, 600]), 1
            )
        )
        self.assertEqual(map_action({"action": "scroll"}, scene.crop)["x"], 250)
        scene.observe({"scene": "loading", "confidence": 1}, 2)
        scene.observe({"scene": "loading", "confidence": 1}, 4)
        self.assertEqual(scene.until, 5)
        self.assertEqual(scene.mode, "office")

    def test_settings(self):
        with self.assertRaises(UserError):
            normalized(dict(fast_url="ws://example.org"))
        with self.assertRaises(UserError):
            normalized(dict(asr_url="http://example.org"))
        with TemporaryDirectory() as folder, patch.dict(os.environ, {}, clear=True):
            from unittest.mock import MagicMock

            vault = MagicMock()
            vault.get_password.return_value = "example-private"
            p = Preferences(folder, vault)
            config = p.save(dict(fast_url="wss://one.test/ws/cua", fast_key="example-private"), {})
            self.assertNotIn("example-private", p.path.read_text())
            self.assertEqual(p.load(), config)
            with self.assertRaises(UserError):
                p.save(dict(config, fast_url="wss://two.test/ws/cua"), config)
