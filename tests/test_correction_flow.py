"""Run the actual streaming loop with synthetic frames, a fake desktop and a gated planner."""

import asyncio
import io
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock

from PIL import Image

from being_cu.brain import PLAN, Run
from being_cu.config import UserError


def jpeg(color):
    data = io.BytesIO()
    Image.new("RGB", (64, 40), color).save(data, "JPEG")
    return data.getvalue()


class CorrectionFlow(IsolatedAsyncioTestCase):
    async def start_stream(self, *, game=False, plan_error=None):
        self.incoming = asyncio.Queue()
        self.frames = asyncio.Queue()
        self.acks = asyncio.Queue()
        self.hints = asyncio.Queue()
        self.actions = []
        self.full, self.crop = jpeg("green"), jpeg("blue")
        self.planning = asyncio.Event()
        self.allow_result = asyncio.Event()
        self.cancelled = asyncio.Event()

        async def device(method, *args):
            if method == "capture":
                cropped = len(args) > 1 and args[1] is not None
                return (self.crop if cropped else self.full), 800, 500
            if method == "execute":
                self.actions.append(args[0]["action"])
                return {"ok": True, "held_keys": []}

        async def plan(*args, **kwargs):
            self.planning.set()
            try:
                await self.allow_result.wait()
            except asyncio.CancelledError:
                self.cancelled.set()
                raise
            if plan_error:
                raise plan_error
            return {"decision": "replan", "directive": "检查其他区域"}

        async def send(packet):
            if packet["type"] == "action_ack":
                self.acks.put_nowait(packet)
            elif packet["type"] == "interrupt":
                self.hints.put_nowait(packet["hint"])

        ws = SimpleNamespace(send_json=AsyncMock(side_effect=send), send_bytes=self.frames.put)
        self.wire = SimpleNamespace(ws=ws, model="fake", receive=self.incoming.get, plan=AsyncMock(side_effect=plan))
        intent = dict(scene="playing", confidence=1, evidence="active", game_crop=[100, 100, 900, 900])
        self.run_task = Run(self.wire, device, Mock(), "检查页面", intent if game else {})
        self.stream = asyncio.create_task(self.run_task.stream())
        self.addAsyncCleanup(self.stop_stream)
        first = await asyncio.wait_for(self.frames.get(), 1)
        self.assertTrue(first.endswith(self.crop if game else self.full))

    async def stop_stream(self):
        if not self.stream.done():
            self.stream.cancel()
        try:
            await asyncio.wait_for(self.stream, 1)
        except asyncio.CancelledError:
            pass

    async def click(self, identity, x=410):
        self.incoming.put_nowait(dict(
            type="action", goal_version=1, action_id=identity, frame_seq=self.run_task.seq,
            action=dict(action="click", x=x, y=500),
        ))
        ack = await asyncio.wait_for(self.acks.get(), 1)
        self.assertEqual(ack["action_id"], identity)
        return ack

    async def trigger(self):
        self.assertTrue((await self.click("a"))["executed"])
        await asyncio.wait_for(self.frames.get(), 1)
        self.assertTrue((await self.click("b", 414))["executed"])
        # Both periodic planning intervals exceed this deadline.
        await asyncio.wait_for(self.planning.wait(), 1)
        kind, prompt, context, *images = self.wire.plan.await_args.args
        self.assertEqual((kind, prompt), ("plan", PLAN))
        self.assertEqual(context["correction"]["reason"], "same_area")
        self.assertEqual(images[-1], self.full)
        self.assertEqual(len(context["recent"]), 2)

    async def test_advice_uses_full_screen_and_does_not_gate_clicks(self):
        await self.start_stream(game=True)
        await self.trigger()
        await asyncio.wait_for(self.frames.get(), 1)
        self.assertTrue((await self.click("c"))["executed"])
        self.assertEqual(self.wire.plan.await_count, 1)
        self.allow_result.set()
        self.assertEqual(await asyncio.wait_for(self.hints.get(), 1), "检查其他区域")
        self.assertEqual(self.run_task.version, 1)
        await asyncio.wait_for(self.frames.get(), 1)
        self.assertTrue((await self.click("d"))["executed"])
        self.assertEqual(self.actions, ["click"] * 4)

    async def test_duplicate_packet_is_not_a_second_click(self):
        await self.start_stream()
        self.assertTrue((await self.click("a"))["executed"])
        self.assertEqual((await self.click("a"))["effect"], "duplicate")
        await asyncio.wait_for(self.frames.get(), 1)
        self.assertEqual(self.actions, ["click"])
        self.wire.plan.assert_not_awaited()

    async def test_one_pending_check_and_a_failed_advisory_do_not_stall_execution(self):
        await self.start_stream(game=True, plan_error=UserError("画面已过期"))
        await self.trigger()
        # Keep repeating after the cooldown would have expired without slowing this test.
        self.run_task.monitor.last_request = -float("inf")
        for identity in ("c", "d", "e"):
            await asyncio.wait_for(self.frames.get(), 1)
            self.assertTrue((await self.click(identity))["executed"])
        self.assertEqual(self.wire.plan.await_count, 1)
        self.allow_result.set()
        await asyncio.wait_for(self.frames.get(), 1)
        self.assertTrue((await self.click("new-target", 800))["executed"])
        self.assertTrue(self.hints.empty())
        self.assertEqual(self.run_task.version, 1)
        self.assertEqual(self.actions, ["click"] * 6)

    async def test_stopping_cancels_pending_correction_and_sends_no_late_hint(self):
        await self.start_stream()
        await self.trigger()
        await self.stop_stream()
        self.allow_result.set()
        self.assertTrue(self.cancelled.is_set())
        self.assertTrue(self.hints.empty())
        self.assertEqual(self.actions, ["click", "click"])
        self.assertEqual(self.wire.ws.send_json.await_args.args[0]["type"], "stop_task")

    async def test_older_periodic_result_cannot_override_advice_or_hide_a_handoff(self):
        for delayed in (False, True):
            for human in (False, True):
                with self.subTest(delayed=delayed, human=human):
                    await self.check_plan_order(delayed, human)

    async def check_plan_order(self, delayed, human):
        sent = asyncio.Event()
        incoming = asyncio.Queue()
        hints = []

        async def send(packet):
            if packet["type"] == "interrupt":
                hints.append(packet["hint"])
                sent.set()

        wire = SimpleNamespace(ws=SimpleNamespace(send_json=send), receive=incoming.get)
        runner = Run(wire, AsyncMock(), Mock(), "检查页面", {})
        runner._frames = lambda ws: asyncio.Event().wait()
        periodic = asyncio.Queue()
        correction = asyncio.Queue()
        periodic.put_nowait(dict(
            _requested_at=1.0, decision="need_human" if human else "replan",
            directive="旧建议", reply="请核实",
        ))
        correction.put_nowait(dict(_requested_at=2.0, decision="replan", directive="新建议"))

        async def plan():
            if periodic.empty():
                # The first periodic result has now been dispatched.
                incoming.put_nowait(dict(type="task.done"))
            if delayed:
                await sent.wait()
            return await periodic.get()

        async def correct():
            runner.monitor.trigger = dict(reason="same_area", step=2)
            return await correction.get()

        runner._plan, runner._correct = plan, correct
        outcome = await asyncio.wait_for(runner.stream(), 1)
        self.assertEqual(outcome, ("need_human", "请核实") if human else ("done", ""))
        # A simultaneous handoff must win before any hint is sent.
        self.assertEqual(hints, [] if human and not delayed else ["新建议"])
        if not human:
            self.assertEqual(runner.directive, "新建议")
