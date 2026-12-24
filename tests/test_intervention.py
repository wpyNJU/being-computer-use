"""Exercise manual control transfer with an in-memory gateway and fake inputs."""

import asyncio
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock

from being_cu.brain import Run
from being_cu.config import UserError
from being_cu.wire import GatewayError


def link(action, review=None):
    queue = asyncio.Queue()

    async def frame(_):
        if action:
            await queue.put(dict(type="action", action=action))

    ws = SimpleNamespace(send_bytes=AsyncMock(side_effect=frame), send_json=AsyncMock(), close=AsyncMock())
    return SimpleNamespace(ws=ws, model="fake", receive=queue.get, plan=AsyncMock(return_value=review))


class Intervention(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.events = []
        self.device = AsyncMock(return_value=(b"jpeg", 800, 400))
        self.old = link(dict(action="need_human", summary="请手动处理"))
        self.new = link(dict(action="done"), dict(decision="done", evidence="核验通过"))
        self.runner = Run(self.old, self.device, lambda *args: self.events.append(args), "原要求", {
            "goal": "原目标", "directive": "旧指令", "scene": "playing", "confidence": 1,
            "evidence": "running", "game_crop": [100, 100, 900, 900],
        })
        self.paused = asyncio.Event()
        self.resume = asyncio.Event()

        async def pause(reason):
            self.reason = reason
            self.paused.set()
            await self.resume.wait()

        @asynccontextmanager
        async def reconnect():
            try:
                yield self.new
            finally:
                await self.new.ws.close()

        self.runner.on_human = pause
        self.runner.reconnect = reconnect

    async def run_to_pause(self):
        task = asyncio.create_task(self.runner.execute())

        async def cleanup():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

        self.addAsyncCleanup(cleanup)
        await asyncio.wait_for(self.paused.wait(), 1)
        self.old.ws.close.assert_awaited_once()
        self.assertEqual(self.old.ws.send_json.await_args.args[0]["type"], "stop_task")
        self.assertIn((("release",), {}), self.device.await_args_list)
        self.assertFalse(self.runner.samples)
        self.new.ws.send_bytes.assert_not_awaited()
        return task

    async def test_wait_pauses_stream_then_resumes_with_new_full_frame_on_new_link(self):
        task = await self.run_to_pause()
        self.assertEqual(self.reason, "请手动处理")
        before = self.device.await_count
        await asyncio.sleep(0.16)  # More than one 8 FPS tick.
        self.assertFalse(task.done())
        self.assertEqual(before, self.device.await_count)
        self.resume.set()
        self.assertEqual(await asyncio.wait_for(task, 1), "核验通过")
        start = self.new.ws.send_json.await_args_list[0].args[0]
        self.assertEqual((start["goal_version"], start["mode"]), (2, "office"))
        ctx = json.loads(start["goal"])
        self.assertEqual((ctx["goal"], ctx["user"], ctx["directive"]), ("原目标", "原要求", ""))
        self.assertEqual(ctx["recent"][-1]["effect"], "user_reported_handled")
        self.assertEqual(self.device.await_args_list[before].args, ("capture", 960, None))
        self.new.ws.close.assert_awaited_once()
        self.assertIn(("activity", "核对操作结果"), self.events)

    async def test_planner_pause_wins_over_simultaneous_fast_action_and_stop_cancels(self):
        self.runner._plan = AsyncMock(return_value=dict(decision="need_human", reply="人工核实"))
        self.old.receive = AsyncMock(return_value=dict(type="action", action=dict(action="click")))
        task = await self.run_to_pause()
        self.assertEqual(self.reason, "人工核实")
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertNotIn("execute", [c.args[0] for c in self.device.await_args_list])
        self.new.ws.send_json.assert_not_awaited()

    async def test_review_requests_user_instead_of_finishing_task(self):
        self.old.receive = AsyncMock(return_value=dict(type="task.done"))
        self.old.plan.return_value = dict(decision="need_human", reply="请检查结果")
        task = await self.run_to_pause()
        self.assertEqual(self.reason, "请检查结果")
        self.resume.set()
        self.assertEqual(await asyncio.wait_for(task, 1), "核验通过")

    async def test_no_handler_and_exhausted_action_budget_stop_safely(self):
        self.runner.on_human = None
        with self.assertRaisesRegex(UserError, "请手动处理"):
            await self.runner.execute()
        self.new.ws.send_json.assert_not_awaited()
        self.runner.steps = 1000
        self.device.return_value = dict(ok=True)
        self.assertIsNone(await self.runner._action(self.old.ws, dict(type="action", action="click", x=500, y=500), []))
        self.assertEqual(self.runner.steps, 1001)

    async def test_fail_and_stale_actions_cannot_request_user_or_take_control(self):
        self.runner.on_human = AsyncMock()
        self.runner.version = 2
        for action in ("need_human", "click", "fail"):
            stale = dict(type="action", action=action, goal_version=1)
            self.assertIsNone(await self.runner._action(self.old.ws, stale, []))
        self.device.assert_not_awaited()
        self.old.receive = AsyncMock(return_value=dict(type="action", action="fail", reason="任务失败"))
        with self.assertRaisesRegex(UserError, "任务失败"):
            await self.runner.execute()
        self.runner.on_human.assert_not_awaited()

    async def test_focus_handoff_is_bounded_and_activity_omits_typed_content(self):
        async def type_text():
            return await self.runner._action(self.old.ws, dict(type="action", action="type", text="私密内容"), [])

        self.device.return_value = dict(ok=False, error="target_not_focused")
        self.assertIsNone(await type_text())
        self.assertIsNone(await type_text())
        self.assertIsNone(await type_text())
        self.assertTrue(self.runner.monitor.ready.is_set())
        self.device.return_value = dict(ok=False, error="overlay_focused")
        self.assertIsNone(await type_text())
        self.assertIn(("activity", "输入文字"), self.events)
        self.assertNotIn("私密内容", str(self.events))

    async def test_timeout_before_first_step_reconnects_once(self):
        self.old.receive = AsyncMock(return_value={"type": "error", "code": "EXECUTION_TIMEOUT"})
        self.assertEqual(await asyncio.wait_for(self.runner.execute(), 2), "核验通过")
        self.assertEqual(self.runner.version, 2)
        self.assertEqual(self.old.receive.await_count, 1)
        self.old.ws.close.assert_awaited_once()
        self.assertNotIn("execute", [c.args[0] for c in self.device.await_args_list])

    async def test_no_retry_on_permanent_fault_and_retries_mid_task_transient(self):
        self.old.receive = AsyncMock(return_value={"type": "error", "code": "UNAUTHORIZED"})
        with self.assertRaisesRegex(GatewayError, "拒绝了凭证"):
            await self.runner.execute()
        self.new.ws.send_bytes.assert_not_awaited()
        self.runner.steps = 3
        self.old.receive = AsyncMock(return_value={"type": "error", "code": "EXECUTION_TIMEOUT"})
        self.assertEqual(await asyncio.wait_for(self.runner.execute(), 2), "核验通过")
        self.assertEqual(self.runner.version, 3)

    async def test_legacy_errors_and_plan_errors_do_not_expose_raw_payload(self):
        for event, expected in (
            (dict(code="FAST_TIMEOUT", message="private"), "超时"),
            (dict(code="UPSTREAM_HTTP_ERROR", status=503), "HTTP 503"),
            (dict(error=dict(code="INVALID_ACTION", detail="private")), "不支持的动作"),
            (dict(summary="private"), "未提供具体原因"),
            (dict(message="失败、超时或返回了无效动作"), "未提供具体原因"),
        ):
            error = GatewayError(event)
            self.assertIn(expected, str(error))
            self.assertNotIn("private", str(error))
        self.assertIn("规划 · 引用的画面已过期", str(GatewayError(dict(code="FRAME_EXPIRED"), planning=True)))
