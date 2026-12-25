"""Verify slow-brain real-clock timing injection and per-step age_s."""

import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from being_cu.brain import PLAN, Run, _is_reload_action


class PlanTimingTests(unittest.IsolatedAsyncioTestCase):
    def _make_run(self, now: float):
        wire = SimpleNamespace(ws=SimpleNamespace(send_json=AsyncMock()), plan=AsyncMock())
        device = AsyncMock(return_value=dict(ok=True, held_keys=[]))
        emit = lambda *args, **kwargs: None
        intent = dict(goal="打开赛车游戏", success="进入游戏画面", scene="desktop", confidence=0.95, evidence="desktop")
        with patch("being_cu.brain.time.monotonic", return_value=now), patch(
            "being_cu.repetition.time.monotonic", return_value=now
        ):
            return Run(wire, device, emit, "打开赛车游戏", intent)

    def test_plan_prompt_enforces_timing_over_step_count(self):
        self.assertIn("timing", PLAN)
        self.assertIn("age_s", PLAN)
        self.assertIn("严禁根据 step 步数估算或编造时间", PLAN)

    def test_is_reload_action_detection(self):
        self.assertTrue(_is_reload_action({"action": "hotkey", "keys": ["f5"]}))
        self.assertTrue(_is_reload_action({"action": "hotkey", "keys": ["ctrl", "r"]}))
        self.assertTrue(_is_reload_action({"action": "hotkey", "keys": ["cmd", "shift", "r"]}))
        self.assertTrue(_is_reload_action({"action": "click", "x": 80, "y": 55}, "点击刷新按钮"))
        self.assertFalse(_is_reload_action({"action": "click", "x": 500, "y": 500}, "点击开始游戏"))
        self.assertFalse(_is_reload_action({"action": "wait"}, "等待加载"))

    async def test_context_injects_real_timing_and_recent_ages(self):
        clock = [100.0]
        run = self._make_run(clock[0])

        with patch("being_cu.brain.time.monotonic", side_effect=lambda: clock[0]), patch(
            "being_cu.repetition.time.monotonic", side_effect=lambda: clock[0]
        ):
            # Step 1 at t=102.0: wait
            clock[0] = 102.0
            await run._action(run.wire.ws, {"type": "action", "seq": 1, "action": "wait"}, [])
            # Slow brain marks loading at t=103.0
            clock[0] = 103.0
            await run._guidance(
                run.wire.ws,
                {"decision": "wait", "scene": "loading", "confidence": 0.9, "evidence": "progress bar 10%"},
            )
            run.last_plan_at = 103.0

            # Step 2 at t=105.5: reload via F5
            clock[0] = 105.5
            await run._action(
                run.wire.ws,
                {"type": "action", "seq": 2, "action": "hotkey", "keys": ["f5"]},
                [],
            )

            # Inspect context at t=107.0 (only 4.0s since loading started, 1.5s since F5)
            clock[0] = 107.0
            ctx = run.context()

        timing = ctx["timing"]
        self.assertEqual(timing["task_elapsed_s"], 7.0)
        self.assertEqual(timing["loading_elapsed_s"], 4.0)
        self.assertEqual(timing["since_last_plan_s"], 4.0)
        self.assertEqual(timing["since_last_reload_s"], 1.5)
        self.assertEqual(timing["recent_span_s"], 5.0)
        self.assertIn("since_last_progress_s", timing)

        self.assertEqual(len(ctx["recent"]), 2)
        self.assertEqual(ctx["recent"][0]["age_s"], 5.0)
        self.assertEqual(ctx["recent"][1]["age_s"], 1.5)
        # Ensure underlying runner.history dicts stay untouched
        self.assertNotIn("age_s", run.history[0])


if __name__ == "__main__":
    unittest.main()
