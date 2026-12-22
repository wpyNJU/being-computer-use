"""Full client/gateway round trips with fake model and desktop, no private inputs."""

import asyncio
import base64
import io
import json
import os
import struct
import threading
import wave
from pathlib import Path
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

    def disarm(self):
        self.armed = False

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
        self.plan_reply = {"decision": "continue", "scene": "desktop"}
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
                ret = self.plan_reply
            else:
                ret = self.actions.pop(0)
                if callable(ret):
                    ret = ret(json.loads(data["messages"][1]["content"][0]["text"]))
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

    async def test_slow_upgrade_stops_before_intent(self):
        with patch("being_cu.wire.HANDSHAKE_SECONDS", 0):
            with self.assertRaisesRegex(UserError, "连接网关超时"):
                async with self.wire.connect():
                    self.fail("Connection should not open after the handshake deadline")
        self.assertFalse(self.calls)
        async with self.wire.connect() as link:
            self.assertFalse(link.closed)

    async def test_invalid_execution_output_survives_gateway_close(self):
        folder = self.chat.trace_dir = Path(self.enterContext(TemporaryDirectory()))
        self.actions = [{"action": "not_an_action", "text": "private"}]
        self.chat.submit("检查页面")
        await asyncio.wait_for(self.chat.turn, 4)
        self.assertTrue(any("第 1 帧" in str(m) and "不支持的动作" in str(m) for m in self.messages),
                        self.messages)
        self.assertNotIn("private", str(self.messages))
        self.assertNotIn("execute", [m for m, _ in self.device.events])
        data = next(folder.glob("task-*.jsonl")).read_text()
        records = [json.loads(line) for line in data.splitlines()]
        self.assertEqual(records[-1]["outcome"], "failed")
        error = next(rec for rec in records if rec["event"] == "wire_error")
        self.assertEqual((error["code"], error["frame_seq"]), ("INVALID_ACTION", 1))
        self.assertIn("wire_disconnected", [rec["event"] for rec in records])
        self.assertNotIn("private", data)
        self.assertNotIn("检查页面", data)

    async def test_complete_turn_log_contains_no_inputs(self):
        folder = self.chat.trace_dir = Path(self.enterContext(TemporaryDirectory()))
        self.actions = [{"action": "type", "text": "secret-input"}, {"action": "done"}]
        self.reviews = [{"decision": "done", "evidence": "private-evidence", "reply": "成功"}]
        self.chat.submit("private-task")
        await asyncio.wait_for(self.chat.turn, 4)
        data = next(folder.glob("task-*.jsonl")).read_text()
        rows = [json.loads(line) for line in data.splitlines()]
        events = [r["event"] for r in rows]
        for event in ("task_start", "intent", "plan_request", "plan_response", "stream_start",
                      "frame_sent", "action_sent", "action_ack", "review_decision", "verified",
                      "keys_released", "task_end"):
            self.assertIn(event, events)
        self.assertEqual(rows[-1]["outcome"], "completed")
        self.assertEqual([r["index"] for r in rows], list(range(1, len(rows) + 1)))
        for secret in ("private-task", "secret-input", "private-evidence", "成功", "fake", "data:image"):
            self.assertNotIn(secret, data)

    async def test_same_area_advice_reaches_execution_via_shared_socket(self):
        folder = self.chat.trace_dir = Path(self.enterContext(TemporaryDirectory()))
        hint = "检查下方尚未显示的内容"
        self.plan_reply = dict(decision="replan", directive=hint)
        click = dict(action="click", x=400, y=500)

        # Only the simulated executor chooses to scroll, and only with the new hint.
        def next_action(context):
            return dict(action="scroll", delta_y=-5) if context.get("guidance") == hint else click

        self.actions = [click, dict(click, x=402), next_action, dict(action="done")]
        self.reviews = [dict(decision="done", evidence="已出现")]
        self.chat.submit("检查页面")
        await asyncio.wait_for(self.chat.turn, 5)
        self.assertEqual(self.sockets, ["/ws/cua"])
        self.assertEqual([args[0]["action"] for m, args in self.device.events if m == "execute"],
                         ["click", "click", "scroll"])
        checks = [c["messages"][1]["content"] for c in self.calls if c["messages"][0]["content"] == PLAN]
        self.assertEqual(len(checks), 1)
        self.assertEqual([part["type"] for part in checks[0]], ["text", "image_url", "image_url"])
        context = json.loads(checks[0][0]["text"])
        self.assertEqual(context["correction"]["reason"], "same_area")
        self.assertEqual(len(context["recent"]), 2)
        data = next(folder.glob("task-*.jsonl")).read_text()
        rows = [json.loads(line) for line in data.splitlines()]
        events = [row["event"] for row in rows]
        trigger = rows[events.index("correction_trigger")]
        self.assertEqual((trigger["step"], trigger["count"], trigger["trigger"]), (2, 2, "same_area"))
        self.assertLess(events.index("correction_decision"), events.index("interrupt_sent"))
        self.assertLess(events.index("interrupt_sent"), next(i for i, r in enumerate(rows)
                                                            if r.get("action") == "scroll"))
        self.assertEqual(rows[-1]["outcome"], "completed")
        self.assertNotIn(hint, data)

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
        # Intent, zoom and both reviews use the detail profile. Only zoom is cropped.
        detail = [args for method, args in self.device.events if method == "capture" and args[0] == 1440]
        self.assertEqual(detail, [(1440,), (1440, (340, 340, 660, 660)), (1440,), (1440,)])
        self.assertEqual(self.device.events[-1][0], "release")

    async def _pause_for_user(self):
        reason = "请手动完成登录。"
        self.actions = [{"action": "need_human", "reason": reason}]
        paused = asyncio.get_running_loop().create_future()

        def emit(*event):
            self.messages.append(event)
            if event[0] == "intervention" and not paused.done():
                paused.set_result(event)

        self.chat.emit = emit
        self.chat.submit("检查一下")
        _, request_id, explanation = await asyncio.wait_for(paused, 3)
        self.assertIs(type(request_id), int)
        self.assertIn(reason, explanation)
        self.assertEqual(self.sockets, ["/ws/cua"])
        self.assertFalse(self.chat.turn.done())
        self.assertIn("release", [m for m, _ in self.device.events])
        return request_id

    async def test_intervention_requires_handled_then_new_socket_and_fresh_frame(self):
        request_id = await self._pause_for_user()
        turn = self.chat.turn
        sent = len(self.calls)
        captures = sum(m == "capture" for m, _ in self.device.events)
        self.chat.submit("检查一下", spoken=True)  # Unintended speech echo cannot confirm a manual step.
        self.chat.handled(request_id + 1)
        await asyncio.sleep(0.4)  # Longer than one office frame interval.
        self.assertIs(self.chat.turn, turn)
        self.assertFalse(turn.done())
        self.assertEqual(len(self.calls), sent)
        self.assertEqual(len(self.sockets), 1)
        self.assertEqual(sum(m == "capture" for m, _ in self.device.events), captures)

        fresh = io.BytesIO()
        Image.new("RGB", (16, 8), "white").save(fresh, "JPEG")
        self.device.frame = fresh.getvalue(), 1200, 600
        self.actions = [{"action": "done", "summary": "已登录"}]
        self.reviews = [{"decision": "done", "evidence": "项目已出现", "reply": "已确认登录"}]
        self.chat.handled(request_id)
        await asyncio.wait_for(turn, 5)
        self.assertEqual(self.sockets, ["/ws/cua", "/ws/cua"])
        self.assertIn(("message", "assistant", "已确认登录"), self.messages)
        self.assertEqual(self.calls[-1]["messages"][0]["content"], REVIEW)
        self.assertGreaterEqual(len(self.calls) - sent, 2)
        for call in self.calls[sent:]:
            parts = call["messages"][1]["content"]
            images = [p["image_url"]["url"] for p in parts if p["type"] == "image_url"]
            self.assertEqual(images, ["data:image/jpeg;base64," + base64.b64encode(fresh.getvalue()).decode()])

    async def test_stop_while_waiting_discards_late_handled(self):
        request_id = await self._pause_for_user()
        sent = len(self.calls)
        turn = self.chat.turn
        self.chat.stop()
        await asyncio.wait_for(asyncio.gather(turn, return_exceptions=True), 2)
        self.chat.handled(request_id)
        await asyncio.sleep(0.25)
        self.assertIs(self.chat.turn, turn)
        self.assertTrue(turn.done())
        self.assertTrue(self.device.cancelled.is_set())
        self.assertEqual(self.sockets, ["/ws/cua"])
        self.assertEqual(len(self.calls), sent)
        self.assertNotIn("execute", [m for m, _ in self.device.events])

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

    async def test_missing_permission_allows_chat_but_no_capture_or_actions(self):
        self.device.arm = AsyncMock(side_effect=UserError("缺少输入权限"))
        self.intent = {"intent": "chat", "reply": "文字正常"}
        self.chat.submit("你好")
        await self.chat.turn
        self.assertIn(("message", "assistant", "文字正常"), self.messages)
        self.intent = {"intent": "task", "goal": "测试任务"}
        self.chat.submit("测试操作")
        await self.chat.turn
        self.assertTrue(any("缺少输入权限" in str(event) for event in self.messages))
        self.assertEqual([m for m, _ in self.device.events], ["release", "release"])
        for call in self.calls:
            content = call["messages"][1]["content"]
            self.assertEqual(len(content), 1)
            self.assertFalse(json.loads(content[0]["text"])["screen_enabled"])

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

    def test_asr_protocols_and_model_defaults(self):
        for url in ("wss://one.test/live", "ws://127.0.0.1:8899/asr", "ws://[::1]/live", "ws://localhost"):
            with self.subTest(url=url):
                self.assertEqual(normalized(dict(asr_url=url))["asr_model"], "volc.seedasr.sauc.duration")
                self.assertEqual(normalized(dict(DEFAULTS, asr_url=url))["asr_model"], "volc.seedasr.sauc.duration")
                self.assertEqual(normalized(dict(asr_url=url, asr_model="1.2.6.1"))["asr_model"],
                                 "volc.seedasr.sauc.duration")
                self.assertEqual(normalized(dict(asr_url=url, asr_model="custom"))["asr_model"], "custom")
        for url in ("https://one.test/speech", "http://127.0.0.1:8001"):
            with self.subTest(url=url):
                self.assertEqual(normalized(dict(asr_url=url))["asr_model"], "whisper-1")
        for url in ("ws://one.test", "ws://192.168.1.1", "wss://a:b@one.test", "wss://one.test?secret=x",
                    "wss://one.test/#fragment", "wss://one.test:0", "wss://one.test/has space", "ftp://one.test"):
            with self.subTest(url=url), self.assertRaises(UserError):
                normalized(dict(asr_url=url))

    def test_duplex_endpoint_rejected_before_vault_access(self):
        from unittest.mock import MagicMock

        for url in ("wss://one.test/v1/realtime/dialogue", "ws://localhost/api/v3/duplex",
                    "https://example.test/proxy/API/v3/Duplex/voice", "wss://example.test/v1/%72ealtime/a",
                    "wss://example.test/api/v3/duplex/?token=private"):
            with self.subTest(url=url), self.assertRaisesRegex(UserError, "全双工.*纯转写"):
                normalized(dict(asr_url=url))
        with TemporaryDirectory() as folder, patch.dict(os.environ, {}, clear=True):
            vault = MagicMock()
            p = Preferences(folder, vault)
            p.path.write_text(json.dumps(dict(fast_url="wss://one.test/ws/cua",
                                              asr_url="wss://example.test/api/v3/duplex/asr",
                                              asr_model="1.2.6.1", stored=["asr"])))
            config = p.load()
            self.assertIn("全双工", p.asr_warning)
            self.assertEqual(config["fast_url"], "wss://one.test/ws/cua")
            self.assertEqual((config["asr_url"], config["asr_key"]), ("", ""))
            vault.get_password.assert_not_called()

    def test_asr_secret_does_not_follow_protocol_or_address_changes(self):
        from unittest.mock import MagicMock

        with TemporaryDirectory() as folder, patch.dict(os.environ, {}, clear=True):
            vault = MagicMock()
            p = Preferences(folder, vault)
            old = p.save(dict(asr_url="https://example.test/asr", asr_key="placeholder"), {})
            self.assertNotIn("placeholder", p.path.read_text())
            with self.assertRaises(UserError):
                p.save(dict(old, asr_url="wss://example.test/asr"), old)
            os.environ["BEING_ASR_URL"] = "wss://two.test/asr"
            new = p.load()
            self.assertEqual(new["asr_key"], "")
            self.assertEqual(new["asr_model"], "volc.seedasr.sauc.duration")
            vault.get_password.assert_not_called()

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
