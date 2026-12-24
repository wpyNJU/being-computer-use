"""Synthetic frames and events only. Nothing is sent, captured or persisted."""

import asyncio
import time
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock, patch

from being_cu.brain import Run
from being_cu.wire import GatewayError


class BrainTraceTests(IsolatedAsyncioTestCase):
    def setUp(self):
        self.events = []
        self.enterContext(patch("being_cu.brain.trace", lambda event, **fields: self.events.append((event, fields))))
        self.ws = AsyncMock()
        self.link = SimpleNamespace(ws=self.ws, model="private", plan=AsyncMock(), receive=AsyncMock())
        self.device = AsyncMock()
        self.run_task = Run(self.link, self.device, Mock(), "private", {"goal": "private"})

    def tearDown(self):
        self.assertNotIn("private", repr(self.events))
        for name, fields in self.events:
            self.assertRegex(name, "^[a-z_]+$")
            for key, value in fields.items():
                self.assertRegex(key, "^[a-z][a-z0-9_]*$")
                self.assertIn(type(value), (str, int, bool))

    async def test_frame_metadata_and_interrupt_only(self):
        self.device.return_value = (b"private", 1200, 600)
        with patch("being_cu.brain.asyncio.sleep", side_effect=asyncio.CancelledError):
            with self.assertRaises(asyncio.CancelledError):
                await self.run_task._frames(self.ws)
        await self.run_task._interrupt(self.ws, "guide-hint")
        self.assertEqual(self.events, [
            ("stream_start", dict(task_id=self.run_task.task_id, version=0, mode="office")),
            ("frame_sent", dict(seq=1, width=1200, height=600, jpeg_bytes=7)),
            ("interrupt_sent", dict(hint="guide-hint")),
        ])

    async def test_mapped_metadata_and_skips_without_keystrokes(self):
        task = self.run_task
        task.samples[3] = time.monotonic() - 0.2
        task.scene.crop = (100, 100, 600, 600)
        self.device.return_value = dict(ok=True, px=180, py=120, held_keys=["private"],
                                        remaining_ms={"private": 150})
        action = dict(action="drag", x=100, y=200, x2=700, y2=900, duration_ms=150, reason="private")
        packet = dict(type="action", frame_seq=3, action_id="private", action=action)
        seen = []
        await task._action(self.ws, packet, seen)
        await task._action(self.ws, packet, seen)
        await task._action(self.ws, dict(packet, frame_seq=123, action_id="private-new"), seen)
        sent, ack, duplicate, stale = self.events
        self.assertEqual([n for n, _ in self.events], ["action_sent", "action_ack", "action_skipped", "action_skipped"])
        self.assertEqual([sent[1][k] for k in ("step", "frame_seq", "x", "y", "x2", "y2", "duration_ms")],
                         [1, 3, 150, 200, 450, 550, 150])
        self.assertGreaterEqual(sent[1]["frame_age_ms"], 199)
        self.assertEqual([ack[1][k] for k in ("px", "py", "held_count", "remaining_ms")], [180, 120, 1, 150])
        self.assertEqual((duplicate[1]["effect"], stale[1]["effect"]), ("duplicate", "stale_frame"))
        self.device.assert_awaited_once()

    async def test_trace_uses_only_known_action_and_rejection_names(self):
        for name, error in (("type", "overlay_blocked"), ("private", "private")):
            self.device.return_value = dict(ok=False, error=error)
            action = dict(action=name, keys="private", text="private", x="private", delta_x=True, y=float("inf"))
            await self.run_task._action(self.ws, dict(type="action", action=action), [])
        self.assertEqual([d["action"] for n, d in self.events if n == "action_sent"], ["type", "unknown"])
        self.assertEqual([d["rejection"] for n, d in self.events if n == "action_ack"], ["overlay_blocked", "unknown"])
        self.assertFalse(any({"x", "delta_x", "y"} & set(d) for _, d in self.events))

    async def test_terminal_error_wins_over_simultaneous_frame_failure(self):
        self.run_task._frames = AsyncMock(side_effect=ConnectionResetError("private"))
        self.run_task._plan = AsyncMock(return_value=dict(decision="need_human", reply="private"))
        for event in (dict(type="error", goal_version=1), dict(type="task.fail")):
            self.link.receive.return_value = dict(event, code="UPSTREAM_HTTP_ERROR", status=503, message="private")
            with self.assertRaises(GatewayError) as error:
                await self.run_task.stream()
            self.assertEqual(error.exception.code, "UPSTREAM_HTTP_ERROR")
            self.assertEqual(self.events[-1][1]["status"], 503)
        self.link.receive.return_value = dict(type="error", goal_version=1, message="private")
        with self.assertRaises(ConnectionResetError):
            await self.run_task.stream()

    async def test_disconnected_ack_keeps_the_local_action_result(self):
        self.device.return_value = dict(ok=True, px=123, py=456)
        self.ws.send_json.side_effect = ConnectionResetError("private")
        with self.assertRaises(ConnectionResetError):
            await self.run_task._action(self.ws, dict(type="action", action="click", x=100, y=400), [])
        event, fields = self.events[-1]
        self.assertEqual(event, "action_ack_failed")
        self.assertEqual((fields["ok"], fields["px"], fields["py"]), (True, 123, 456))

    async def test_controller_state_only_for_executed_game_controls(self):
        self.device.return_value = dict(ok=True, pressed=["a"], held_keys=["w", "a", "private"])
        packet = dict(type="action", action=dict(action="key_hold", keys="private"))
        await self.run_task._action(self.ws, packet, [])
        self.assertNotIn("game_held_keys", self.events[-1][1])
        self.run_task.scene.mode = "game"
        await self.run_task._action(self.ws, packet, [])
        self.assertEqual(self.events[-1][1]["game_held_keys"], "w.a")
        await self.run_task._action(self.ws, dict(type="action", action="type", text="private"), [])
        self.assertNotIn("game_held_keys", self.events[-1][1])

    async def test_normal_action_does_not_preempt_manual_intervention(self):
        self.run_task._frames = AsyncMock()
        self.run_task._plan = AsyncMock(return_value=dict(decision="need_human", scene="private", reply="请登录"))
        self.link.receive.return_value = dict(type="action", action={"action": "click"})
        self.assertEqual(await self.run_task.stream(), ("need_human", "请登录"))
        self.device.assert_awaited_once_with("release")
        self.assertEqual(self.events, [
            ("planner_decision", dict(version=1, step=0, decision="need_human", scene="unknown", reply="请登录"))
        ])

    async def test_terminal_and_review_retry_no_claim_or_reply(self):
        self.run_task.stream = AsyncMock(return_value=("done", "private"))
        self.device.return_value = (b"private", 1200, 600)
        self.link.plan.side_effect = [
            dict(decision="replan", directive="private"),
            dict(decision="done", evidence="private", reply="private"),
        ]
        with patch("being_cu.brain.asyncio.sleep", AsyncMock()):
            self.assertEqual(await self.run_task.execute(), "private")
        self.assertEqual([n for n, _ in self.events], [
            "stream_terminal", "review_decision", "retry", "stream_terminal", "review_decision"
        ])
        self.assertEqual(self.events[-1][1]["decision"], "done")
