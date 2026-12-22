"""Exercise both ends of the adapter on loopback with a fake model."""

import asyncio
import base64
import io
import json
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

from aiohttp import WSServerHandshakeError, web
from aiohttp.test_utils import TestClient, TestServer
from PIL import Image

from gateway.server import Backend, Config, make_app
from gateway.stream import HEADER


def picture():
    image = io.BytesIO()
    Image.new("RGB", (8, 8)).save(image, "JPEG")
    return image.getvalue()


def packet(seq):
    return HEADER.pack(1, 0, 800, 600, seq, 0) + picture()


def start(version):
    return dict(
        type="start_task",
        task_id="test",
        goal="观察",
        mode="game",
        goal_version=version,
        screen_width=800,
        screen_height=600,
    )


class AdapterTest(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.calls = asyncio.Queue()
        self.release = asyncio.Event()
        self.release.set()
        self.slow_release = asyncio.Event()
        self.slow_release.set()
        self.addCleanup(self.slow_release.set)
        self.addCleanup(self.release.set)
        self.response = {"action": "wait"}
        self.upstream = None

        async def completion(request):
            self.assertEqual(request.headers.get("Authorization"), "Bearer upstream-only")
            payload = await request.json()
            self.calls.put_nowait(payload)
            system = payload["messages"][0]["content"]
            if system == "broken":
                return web.Response(status=503, text="private upstream body")
            if self.upstream is not None:
                return self.upstream
            if system == "slow":
                await self.slow_release.wait()
            else:
                await self.release.wait()
            return web.json_response({"choices": [{"message": {"content": json.dumps(self.response)}}]})

        api = web.Application()
        api.router.add_post("/v1/chat/completions", completion)
        upstream = TestServer(api)
        await upstream.start_server()
        self.addAsyncCleanup(upstream.close)
        url = str(upstream.make_url("/v1"))
        cfg = Config("desktop-only", url, "local-qwen", "upstream-only")
        self.client = TestClient(TestServer(make_app(cfg)))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

    async def connect(self, path):
        ws = await self.client.ws_connect(path, headers={"Authorization": "Bearer desktop-only"})
        self.addAsyncCleanup(ws.close)
        return ws

    async def test_requires_bearer(self):
        with self.assertRaises(WSServerHandshakeError) as error:
            await self.client.ws_connect("/ws/cua")
        self.assertEqual(error.exception.status, 401)

    async def test_review(self):
        ws = await self.connect("/ws/cua")
        self.response = {"decision": "replan"}
        await ws.send_json(
            dict(
                type="plan",
                request_id="r",
                kind="review",
                model="ignored",
                system="verify",
                context={"goal": "test"},
                images=[base64.b64encode(picture()).decode()],
            )
        )
        self.assertEqual(
            await ws.receive_json(timeout=2), dict(type="plan_result", request_id="r", result=self.response)
        )
        body = self.calls.get_nowait()
        self.assertEqual(body["model"], "local-qwen")
        self.assertEqual(body["messages"][0]["content"], "verify")
        self.assertEqual(body["messages"][1]["content"][1]["type"], "image_url")

    async def test_reject_invalid_image(self):
        ws = await self.connect("/ws/cua")
        await ws.send_json(
            dict(
                type="plan", request_id=1, kind="intent", system="test", context={}, images=["not an image"]
            )
        )
        error = await ws.receive_json(timeout=2)
        self.assertEqual((error["type"], error["code"], error["request_id"]), ("error", "INVALID_PLAN", 1))
        self.assertNotIn("not an image", str(error))
        self.assertTrue(self.calls.empty())

    async def test_invalid_frame_reports_only_available_identifiers(self):
        for frame in (b"short", HEADER.pack(1, 0, 800, 600, 31, 0) + b"private pixels"):
            with self.subTest(length=len(frame)):
                ws = await self.connect("/ws/cua")
                await ws.send_json(start(7))
                await ws.receive_json(timeout=2)
                await ws.send_bytes(frame)
                error = await ws.receive_json(timeout=2)
                self.assertEqual(error["code"], "INVALID_FRAME")
                self.assertEqual(error["goal_version"], 7)
                if len(frame) >= HEADER.size:
                    self.assertEqual((error["seq"], error["frame_seq"]), (31, 31))
                else:
                    self.assertNotIn("seq", error)
                    self.assertNotIn("frame_seq", error)
                self.assertNotIn("private", str(error))
                await ws.close()
        self.assertTrue(self.calls.empty())

    async def test_model_failures_are_distinct_and_do_not_expose_content(self):
        ws = await self.connect("/ws/cua")
        request = dict(type="plan", request_id="p", kind="review", system="private", context={})
        for reason, code in (
            ("length", "MODEL_TRUNCATED"),
            ("content_filter", "MODEL_FILTERED"),
            ("stop", "INVALID_MODEL_OUTPUT"),
        ):
            with self.subTest(reason=reason):
                choice = {"finish_reason": reason, "message": {"content": "private model text"}}
                self.upstream = web.json_response({"choices": [choice]})
                await ws.send_json(request)
                error = await ws.receive_json(timeout=2)
                self.assertEqual((error["code"], error["request_id"]), (code, "p"))
                self.assertNotIn("private", str(error))
        for malformed in (web.json_response({"choices": []}), web.Response(text="private non-JSON response")):
            self.upstream = malformed
            await ws.send_json(request)
            error = await ws.receive_json(timeout=2)
            self.assertEqual(error["code"], "INVALID_MODEL_OUTPUT")
            self.assertNotIn("private", str(error))

    async def test_execution_error_includes_frame_and_only_integer_http_status(self):
        self.upstream = web.Response(status=429, text="private rate limit details")
        ws = await self.connect("/ws/cua")
        await ws.send_json(start(3))
        await ws.receive_json(timeout=2)
        await ws.send_bytes(packet(42))
        error = await ws.receive_json(timeout=2)
        self.assertEqual((error["code"], error["status"]), ("UPSTREAM_HTTP_ERROR", 429))
        self.assertEqual((error["goal_version"], error["seq"], error["frame_seq"]), (3, 42, 42))
        self.assertNotIn("request_id", error)
        self.assertNotIn("private", str(error))
        await ws.close()

    async def test_timeout_and_unexpected_failure_identify_request_stage(self):
        for exception, suffix in ((TimeoutError, "TIMEOUT"), (RuntimeError, "FAILED")):
            with self.subTest(suffix=suffix), patch.object(
                Backend, "_post", AsyncMock(side_effect=exception("private upstream detail"))
            ):
                ws = await self.connect("/ws/cua")
                await ws.send_json(start(7))
                await ws.receive_json(timeout=2)
                await ws.send_json(dict(type="plan", request_id=0, kind="intent", system="test", context={}))
                plan = await ws.receive_json(timeout=2)
                self.assertEqual((plan["request_id"], plan["code"]), (0, "PLANNING_" + suffix))
                await ws.send_bytes(packet(9))
                execution = await ws.receive_json(timeout=2)
                self.assertEqual(execution["code"], "EXECUTION_" + suffix)
                self.assertEqual((execution["goal_version"], execution["frame_seq"], execution["seq"]), (7, 9, 9))
                for error in (execution, plan):
                    self.assertEqual(error["type"], "error")
                    self.assertNotIn("private", str(error))
                    self.assertNotIn("status", error)
                await ws.close()

    async def test_fast_requires_matching_ack_and_fresh_frame(self):
        ws = await self.connect("/ws/cua")
        self.release.clear()
        await ws.send_json(start(1))
        self.assertEqual((await ws.receive_json(timeout=2))["type"], "ready")
        await ws.send_bytes(packet(1))
        body = await asyncio.wait_for(self.calls.get(), 2)
        self.assertEqual(body["model"], "local-qwen")
        for n in range(2, 10):
            await ws.send_bytes(packet(n))
        self.release.set()
        action = await ws.receive_json(timeout=2)
        self.assertEqual(action["frame_seq"], 1)
        self.assertEqual(action["action"], self.response)
        await ws.send_json(dict(type="action_ack", action_id="stale", seq=1))
        await ws.send_bytes(packet(10))
        await ws.send_json(dict(type="action_ack", action_id=action["action_id"], held_keys=["k"]))
        await ws.send_bytes(packet(11))
        updated = await ws.receive_json(timeout=2)
        self.assertEqual(updated["frame_seq"], 11)
        next_body = self.calls.get_nowait()
        context = json.loads(next_body["messages"][1]["content"][0]["text"])
        self.assertEqual(context["recent"][-1]["feedback"]["held_keys"], ["k"])
        await ws.send_json({"type": "stop_task"})

    async def test_goal_switch_while_generating(self):
        ws = await self.connect("/ws/cua")
        self.release.clear()
        await ws.send_json(start(1))
        await ws.receive_json(timeout=2)
        await ws.send_bytes(packet(1))
        await asyncio.wait_for(self.calls.get(), 2)
        await ws.send_json(start(2))
        self.assertEqual((await ws.receive_json(timeout=2))["type"], "ready")
        await ws.send_json(dict(type="interrupt", hint="new advice"))
        await ws.send_bytes(packet(2))
        self.release.set()
        action = await ws.receive_json(timeout=2)
        self.assertEqual((action["goal_version"], action["frame_seq"]), (2, 2))
        body = self.calls.get_nowait()
        self.assertIn("new advice", body["messages"][1]["content"][0]["text"])

    async def test_fast_rejects_unknown_action(self):
        self.response = {"action": "run_code", "text": "discard"}
        ws = await self.connect("/ws/cua")
        await ws.send_json(start(1))
        await ws.receive_json(timeout=2)
        await ws.send_bytes(packet(1))
        response = await ws.receive_json(timeout=2)
        self.assertEqual(response["type"], "error")
        self.assertEqual(response["code"], "INVALID_ACTION")
        self.assertEqual((response["goal_version"], response["frame_seq"], response["seq"]), (1, 1, 1))
        self.assertNotIn("discard", str(response))
        await ws.close()

    async def test_planning_does_not_block_fast_actions(self):
        ws = await self.connect("/ws/cua")
        self.slow_release.clear()
        await ws.send_json(start(1))
        await ws.receive_json(timeout=2)
        await ws.send_json(dict(type="plan", request_id="slow", kind="intent", system="slow", context={}))
        await asyncio.wait_for(self.calls.get(), 2)
        await ws.send_bytes(packet(1))
        self.assertEqual((await ws.receive_json(timeout=2))["type"], "action")
        await ws.send_json(dict(type="plan", request_id="other", kind="zoom", system="verify", context={}))
        self.assertEqual((await ws.receive_json(timeout=2))["request_id"], "other")
        self.slow_release.set()
        self.assertEqual((await ws.receive_json(timeout=2))["request_id"], "slow")

    async def test_cancel_and_error_leave_fast_stream_active(self):
        ws = await self.connect("/ws/cua")
        self.slow_release.clear()
        await ws.send_json(start(1))
        await ws.receive_json(timeout=2)
        await ws.send_json(dict(type="plan", request_id="slow", kind="intent", system="slow", context={}))
        await asyncio.wait_for(self.calls.get(), 2)
        await ws.send_json(dict(type="cancel_plan", request_id="slow"))
        await ws.send_json(dict(type="plan", request_id="err", kind="intent", system="broken", context={}))
        err = await ws.receive_json(timeout=2)
        self.assertEqual((err["type"], err["request_id"]), ("error", "err"))
        self.assertEqual((err["code"], err["status"]), ("UPSTREAM_HTTP_ERROR", 503))
        self.assertNotIn("private", str(err))
        self.slow_release.set()
        await ws.send_bytes(packet(1))
        self.assertEqual((await ws.receive_json(timeout=2))["type"], "action")

    async def test_cache_includes_skipped_frames_and_resets(self):
        ws = await self.connect("/ws/cua")
        await ws.send_json(start(1))
        await ws.receive_json(timeout=2)
        await ws.send_bytes(packet(1))
        await ws.receive_json(timeout=2)
        self.calls.get_nowait()
        # No ACK. These frames must be cached without additional fast inference.
        for n in range(2, 18):
            await ws.send_bytes(packet(n))
        request = dict(type="plan", request_id="r", kind="plan", context={}, system="verify")
        await ws.send_json(dict(request, frame_seqs=[1]))
        error = await ws.receive_json(timeout=2)
        self.assertEqual((error["type"], error["code"], error["request_id"]), ("error", "FRAME_EXPIRED", "r"))
        await ws.send_json(dict(request, frame_seqs=[2, 17]))
        self.assertEqual((await ws.receive_json(timeout=2))["type"], "plan_result")
        parts = self.calls.get_nowait()["messages"][1]["content"]
        self.assertEqual([p["type"] for p in parts], ["text", "image_url", "image_url"])
        await ws.send_json(start(2))
        self.assertEqual((await ws.receive_json(timeout=2))["type"], "ready")
        await ws.send_json(dict(request, frame_seqs=[17]))
        self.assertEqual((await ws.receive_json(timeout=2))["type"], "error")
        self.assertTrue(self.calls.empty())

    async def test_stop_keeps_review_and_new_task_on_same_connection(self):
        ws = await self.connect("/ws/cua")
        self.release.clear()
        await ws.send_json(start(1))
        await ws.receive_json(timeout=2)
        await ws.send_bytes(packet(1))
        await asyncio.wait_for(self.calls.get(), 2)
        await ws.send_json(dict(type="stop_task"))
        await ws.send_bytes(packet(2))
        await ws.send_json(
            dict(
                type="plan",
                request_id="r",
                kind="review",
                system="slow",
                context={},
                images=[base64.b64encode(picture()).decode()],
            )
        )
        self.assertEqual((await ws.receive_json(timeout=2))["type"], "plan_result")
        self.release.set()
        await ws.send_json(start(2))
        self.assertEqual((await ws.receive_json(timeout=2))["type"], "ready")
        await ws.send_bytes(packet(1))
        self.assertEqual((await ws.receive_json(timeout=2))["goal_version"], 2)
