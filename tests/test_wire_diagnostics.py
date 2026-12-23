"""Exercise the WSS reader, terminal ordering and sanitized traces without network access."""

import asyncio
import json
from contextlib import asynccontextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import Mock

import aiohttp

from being_cu.config import UserError
from being_cu.diagnostics import task_trace
from being_cu.wire import GatewayError, Link, Wire


PRIVATE = "private-marker"


class Socket:
    def __init__(self):
        self.closed = False
        self.incoming = asyncio.Queue()
        self.outgoing = asyncio.Queue()

    @asynccontextmanager
    async def open(self, *args, **kwargs):
        try:
            yield self
        finally:
            self.closed = True
            self.close_code = 1000

    async def send_json(self, packet):
        self.outgoing.put_nowait(packet)

    async def __aiter__(self):
        while (packet := await self.incoming.get()) is not None:
            yield SimpleNamespace(type=aiohttp.WSMsgType.TEXT, json=lambda: packet)


class WireDiagnostics(IsolatedAsyncioTestCase):
    def setUp(self):
        folder = self.enterContext(TemporaryDirectory())
        self.enterContext(task_trace(folder, "text"))
        self.path = next(Path(folder).glob("*.jsonl"))
        self.ws = Socket()
        self.wire = Wire(SimpleNamespace(ws_connect=self.ws.open), {
            "fast_url": f"wss://{PRIVATE}.example/ws/cua", "fast_key": PRIVATE, "model": PRIVATE,
        })

    def records(self, name):
        raw = self.path.read_text(encoding="utf-8")
        self.assertNotIn(PRIVATE, raw)
        return [row for row in map(json.loads, raw.splitlines()) if row["event"] == name]

    def test_field_aliases_generic_codes_and_nested_errors(self):
        for event, code, source in (
            (dict(error_code="INVALID_ACTION"), "INVALID_ACTION", "service"),
            (dict(error=dict(code="OLD"), message="upstream timeout"), "EXECUTION_TIMEOUT", "inferred"),
            (dict(code="EXECUTION_FAILED", message="unsupported interrupt"), "UNSUPPORTED_MESSAGE", "inferred"),
            (dict(finish_reason="length"), "MODEL_TRUNCATED", "inferred"),
            (dict(summary="模型输出达到长度上限"), "MODEL_TRUNCATED", "inferred"),
            (dict(code=PRIVATE, detail="超时或无效动作"), "EXECUTION_FAILED", "unclassified"),
        ):
            with self.subTest(code=code):
                error = GatewayError(event)
                self.assertEqual((error.code, error.code_source), (code, source))
                self.assertNotIn(PRIVATE, str(error))
        for event, status, source in (
            (dict(error=dict(status_code="503")), 503, "field"),
            (dict(message="HTTP 429 " + PRIVATE), 429, "message"),
        ):
            error = GatewayError(event)
            self.assertEqual((error.code, error.status, error.status_source), ("UPSTREAM_HTTP_ERROR", status, source))
            self.assertTrue(error.transient)
            self.assertNotIn(PRIVATE, str(error))

    async def test_terminal_order_empty_rid_and_unmatched_packets_on_close(self):
        link = Link(self.ws, PRIVATE)
        foreign = "f" * 24
        for packet in (
            dict(type="action", action="click"),
            dict(type="error", request_id=foreign, message=PRIVATE),
            dict(type="plan_result", request_id=[PRIVATE]),
            dict(type="error", request_id="", error_code="INVALID_ACTION", detail=PRIVATE,
                 goal_version=7, seq=10, frame_seq=9),
            dict(type="task.fail", summary=PRIVATE, frame_seq=PRIVATE),
            None,
        ):
            self.ws.incoming.put_nowait(packet)
        await link.read()
        self.assertEqual((await link.receive())["error_code"], "INVALID_ACTION")
        self.assertEqual((await link.receive())["type"], "task.fail")
        with self.assertRaisesRegex(UserError, "断开"):
            await link.receive()
        self.assertEqual(len(self.records("wire_rpc_ignored")), 2)
        ignored, first, last = self.records("wire_error")
        self.assertEqual(ignored["stage"], "unmatched")
        self.assertNotIn(foreign, self.path.read_text())
        self.assertTrue(first["has_error_code"] and first["has_detail"])
        self.assertEqual((first["version"], first["seq"], first["frame_seq"]), (7, 10, 9))
        self.assertEqual(first["code_source"], "service")
        self.assertEqual(last["code_source"], "unclassified")
        self.assertNotIn("frame_seq", last)

    async def test_plan_trace_matches_only_generated_ids_and_never_logs_payloads(self):
        async with asyncio.timeout(2), self.wire.connect() as link:
            for kind in ("review", "zoom"):
                task = asyncio.create_task(link.plan(kind, PRIVATE, {"goal": PRIVATE}, PRIVATE.encode()))
                request = await self.ws.outgoing.get()
                rid = request["request_id"]
                if kind == "review":
                    self.ws.incoming.put_nowait(dict(type="plan_result", request_id=rid, result={"reply": PRIVATE}))
                    self.assertEqual((await task)["reply"], PRIVATE)
                else:
                    self.ws.incoming.put_nowait(dict(type="error", request_id=rid,
                        error=dict(code="UPSTREAM_HTTP_ERROR", status=503, message=PRIVATE)))
                    with self.assertRaisesRegex(GatewayError, "规划.*HTTP 503"):
                        await task
        self.assertEqual(len(self.records("wire_connected")), 1)
        self.assertEqual(self.records("wire_disconnected")[0]["close_code"], 1000)
        requests = self.records("plan_request")
        terminals = self.records("plan_response") + self.records("plan_error")
        self.assertEqual(len(requests), 2)
        self.assertEqual(len(terminals), 2)
        for sent, received in zip(requests, terminals, strict=True):
            self.assertRegex(sent["request_id"], "^[0-9a-f]{24}$")
            self.assertEqual(sent["request_id"], received["request_id"])
            self.assertEqual(sent["kind"], received["kind"])
            self.assertGreaterEqual(received["elapsed_ms"], 0)
        error = self.records("wire_error")[0]
        self.assertEqual(error["request_id"], requests[1]["request_id"])
        self.assertEqual((error["stage"], error["status_source"], error["status"]), ("planning", "field", 503))

    async def test_pending_plans_do_not_block_actions_or_mix_up_out_of_order_replies(self):
        async with asyncio.timeout(2), self.wire.connect() as link, asyncio.TaskGroup() as group:
            plan = group.create_task(link.plan("plan", PRIVATE, {}, frame_seqs=(3, 4)))
            first = await self.ws.outgoing.get()
            zoom = group.create_task(link.plan("zoom", PRIVATE, {}, b"crop"))
            second = await self.ws.outgoing.get()
            self.assertEqual(first["frame_seqs"], [3, 4])
            self.assertNotEqual(first["request_id"], second["request_id"])
            action = dict(type="action", frame_seq=5, action={"action": "wait"})
            self.ws.incoming.put_nowait(action)
            self.assertEqual(await link.receive(), action)
            self.ws.incoming.put_nowait(dict(type="plan_result", request_id=second["request_id"],
                                             result={"detail": "ok"}))
            self.assertEqual(await zoom, {"detail": "ok"})
            self.assertFalse(plan.done())
            self.ws.incoming.put_nowait(dict(type="plan_result", request_id=first["request_id"],
                                             result={"decision": "continue"}))
            self.assertEqual(await plan, {"decision": "continue"})

    async def test_connection_and_reader_failures_never_log_raw_exceptions(self):
        self.wire.http.ws_connect = Mock(side_effect=ConnectionError(PRIVATE))
        with self.assertRaises(UserError):
            async with self.wire.connect():
                self.fail("unexpected connection")
        self.assertEqual(self.records("wire_connect_error")[0]["exception"], "ConnectionError")
        self.ws.incoming.put_nowait([PRIVATE])
        await Link(self.ws, PRIVATE).read()
        self.assertEqual(self.records("wire_read_error")[0]["outcome"], "invalid_event")

    async def test_cancelled_plan_still_sends_cancel_and_ignores_late_response(self):
        async with asyncio.timeout(2), self.wire.connect() as link:
            task = asyncio.create_task(link.plan("plan", PRIVATE, {}, frame_seqs=(1, 2)))
            rid = (await self.ws.outgoing.get())["request_id"]
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            self.assertEqual(await self.ws.outgoing.get(), dict(type="cancel_plan", request_id=rid))
            self.ws.incoming.put_nowait(dict(type="error", request_id=rid, detail=PRIVATE))
            self.ws.incoming.put_nowait(dict(type="ready"))
            self.assertEqual((await link.receive())["type"], "ready")
        self.assertEqual(self.records("plan_response")[0]["outcome"], "cancelled")
        self.assertEqual(self.records("wire_rpc_ignored")[0]["outcome"], "late")
