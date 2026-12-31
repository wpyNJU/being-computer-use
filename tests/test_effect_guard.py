"""Offline invariants for the action/observer boundary. No physical I/O."""
import asyncio
import time
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock, patch

from being_cu.brain import Run, Scene, map_action
from being_cu.diagnostics import BUILD_ID, task_trace
from being_cu.runtime import Conversation


class Effects(IsolatedAsyncioTestCase):
    def setUp(self):
        self.ws = AsyncMock()
        self.link = SimpleNamespace(ws=self.ws, plan=AsyncMock(), receive=AsyncMock())
        self.device = AsyncMock(return_value={'ok': True})
        self.run_task = Run(self.link, self.device, Mock(), 'private', {})
        self.click = dict(action='click', x=500, y=400, expected='private target opens')

    async def fire(self, action=None, **extra):
        r = self.run_task
        r.seq += 1
        r.samples[r.seq] = time.monotonic()
        r.images[r.seq] = b'before'
        event = dict(type='action', action=action or self.click, frame_seq=r.seq, **extra)
        self.outcome = await r._action(self.ws, event, [])
        return self.ws.send_json.await_args.args[0]

    async def proof(self, screen=b'after', **fields):
        r = self.run_task
        proof = dict(step=r.steps, outcome='progress', expected=self.click['expected'],
                     evidence='target panel absent before, present after', target_changed=True,
                     before='panel absent', after='panel visible')
        proof.update(fields)
        self.link.plan.return_value = dict(decision='continue', verification=proof)
        self.device.return_value = (screen, 800, 600)
        with patch('being_cu.brain.asyncio.sleep', AsyncMock()):
            reply = await r._plan()
        self.device.return_value = {'ok': True}
        return reply

    async def test_ack_animation_wrong_target_and_identical_frame_not_progress(self):
        r = self.run_task
        self.assertEqual((await self.fire())['effect'], 'unverified')
        r.monitor.frame(b'clock', time.monotonic())
        self.assertEqual(r.history[-1]['effect'], 'changed_unverified')
        for change in (dict(screen=b'before'), dict(step=0), dict(expected='another'),
                       dict(evidence=' '), dict(target_changed=False), dict(outcome='unknown')):
            await r._guidance(self.ws, await self.proof(**change))
            self.assertEqual(r.guard.attempts, 1)
        await r._guidance(self.ws, await self.proof())
        self.assertEqual(r.history[-1]['effect'], 'confirmed_progress')
        self.assertEqual(r.guard.attempts, 0)

    async def test_late_proof_cannot_credit_another_action(self):
        r = self.run_task
        await self.fire()
        old = await self.proof()
        await self.fire(dict(self.click, x=100))
        await r._guidance(self.ws, old)
        self.assertEqual(r.guard.attempts, 2)
        self.assertEqual(r.history[-1]['effect'], 'unverified')

    async def test_progress_allows_continuous_scrolling(self):
        r = self.run_task
        for _ in range(28):
            self.assertTrue((await self.fire(dict(action='scroll', delta_y=-4, expected=self.click['expected'])))['executed'])
            await r._guidance(self.ws, await self.proof())
            self.assertEqual(r.history[-1]['effect'], 'confirmed_progress')
            self.assertFalse(r.monitor.ready.is_set())

    async def test_rejection_is_not_an_observation(self):
        self.device.return_value = dict(ok=False, error='overlay_blocked')
        self.assertEqual((await self.fire())['effect'], 'rejected')
        self.assertIsNone(self.run_task.guard.pending)

    async def test_same_strategy_during_check_and_fresh_alternative(self):
        r = self.run_task
        await self.fire()
        await self.fire(dict(self.click, x=505))
        self.assertTrue(r.monitor.ready.is_set())
        # Repeated clicks are not blocked locally; they execute and notify the slow brain.
        self.assertTrue((await self.fire(dict(self.click, action='double_click')))['executed'])
        await r._guidance(self.ws, dict(decision='replan', reply='一直在素材页和文稿页切换', directive='点击上方按钮 [300, 120]'))
        interrupts = [c.args[0] for c in self.ws.send_json.await_args_list if c.args[0].get('type') == 'interrupt']
        self.assertTrue(interrupts)
        self.assertIn('一直在素材页和文稿页切换', interrupts[-1]['hint'])
        self.assertIn('点击上方按钮 [300, 120]', interrupts[-1]['hint'])
        self.assertIn('click(505,400)', interrupts[-1]['hint'])
        self.assertEqual((await self.fire(guidance_revision=0))['effect'], 'stale_guidance')
        self.assertTrue((await self.fire(dict(self.click, x=820), guidance_revision=1))['executed'])
        self.assertEqual(r.steps, 4)

    async def test_negative_assessment_jitter_and_bounded_retries(self):
        r = self.run_task
        await self.fire()
        await r._guidance(self.ws, await self.proof(outcome='no_progress', target_changed=False))
        self.assertEqual(r.history[-1]['effect'], 'no_progress')
        r.monitor.ready.clear()
        self.assertTrue((await self.fire(dict(self.click, x=512)))['executed'])
        # Repeated action after negative assessment delegates judgment to the slow brain without local pause.
        self.assertTrue(r.monitor.ready.is_set())
        self.assertIsNone(self.outcome)
        self.assertEqual(r.steps, 2)

    async def test_loading_survives_unknown_and_does_not_block_actions(self):
        r = self.run_task
        await r._guidance(self.ws, dict(decision='wait'))
        start = r.guard.loading_since
        await r._guidance(self.ws, dict(scene='unknown'))
        self.assertTrue(r.scene.waiting)
        # Actions are not locally swallowed during waiting; fast brain can still act (e.g. close/navigate).
        self.assertTrue((await self.fire())['executed'])
        self.assertIsNone(r.guard.limit(start+30, True))
        self.assertEqual(r.guard.limit(start+91, True), 'loading')
        await r._guidance(self.ws, dict(scene='desktop', decision='continue'))
        self.assertTrue((await self.fire())['executed'])

    async def test_game_hold_renewal_and_release(self):
        r = self.run_task
        r.scene.mode = 'game'
        for _ in range(64):
            self.assertTrue((await self.fire(dict(action='key_hold', keys='w', duration_ms=2000)))['executed'])
        self.assertFalse(r.monitor.ready.is_set())
        self.assertTrue((await self.fire(dict(action='key_up', keys='all')))['executed'])
        self.assertIsNone(r.guard.limit(time.monotonic(), False))

    async def test_multi_action_chunk_executes_in_order_and_stops_on_failure(self):
        r = self.run_task
        r.scene.mode = 'game'
        r.seq += 1
        r.samples[r.seq] = time.monotonic()
        r.images[r.seq] = b'frame1'
        actions = [
            dict(action='key_hold', keys='w', duration_ms=600),
            dict(action='key_hold', keys='d', duration_ms=200),
            dict(action='key_hold', keys='a', duration_ms=150),
        ]
        await r._action(self.ws, dict(type='action', action=actions[0], actions=actions, frame_seq=r.seq, action_id='b1'), [])
        ack = self.ws.send_json.await_args.args[0]
        self.assertEqual(r.steps, 3)
        self.assertTrue(ack['ok'])
        self.assertEqual(ack['executed_count'], 3)
        self.assertEqual(len(ack['results']), 3)

        # Mid-batch rejection stops early and reports executed_count.
        self.device.side_effect = [{'ok': True}, {'ok': False, 'error': 'target_not_focused'}]
        r.seq += 1
        r.samples[r.seq] = time.monotonic()
        r.images[r.seq] = b'frame2'
        await r._action(self.ws, dict(type='action', action=actions[0], actions=actions, frame_seq=r.seq, action_id='b2'), [])
        ack2 = self.ws.send_json.await_args.args[0]
        self.assertFalse(ack2['ok'])
        self.assertEqual(ack2['executed_count'], 2)
        self.assertEqual(len(ack2['results']), 2)

    async def test_game_v2_receding_horizon_acks_immediately_and_overwrites_tail(self):
        r = self.run_task
        r.scene.mode = 'game'
        r.stream_started = time.monotonic()
        r.seq += 1
        r.samples[r.seq] = time.monotonic()
        r.images[r.seq] = b'f1'
        chunk1 = [
            dict(action='key_hold', keys='w', duration_ms=600),
            dict(action='key_hold', keys='d', duration_ms=200),
            dict(action='key_hold', keys='a', duration_ms=200),
        ]
        await r._action(self.ws, dict(type='action', action=chunk1[0], actions=chunk1, frame_seq=r.seq, action_id='v1'), [])
        ack1 = self.ws.send_json.await_args.args[0]
        self.assertTrue(ack1['ok'])
        self.assertEqual(ack1['executed_count'], 1)
        self.assertEqual(r.steps, 1)
        self.assertIsNotNone(r._tail_task)
        first_tail = r._tail_task

        # New chunk arrives immediately -> overwrites old tail before a2/a3 run.
        r.seq += 1
        r.samples[r.seq] = time.monotonic()
        r.images[r.seq] = b'f2'
        chunk2 = [dict(action='key_hold', keys='space', duration_ms=250)]
        await r._action(self.ws, dict(type='action', action=chunk2[0], actions=chunk2, frame_seq=r.seq, action_id='v2'), [])
        self.assertTrue(first_tail.cancelled())
        self.assertEqual(r.steps, 2)
        await r._cancel_tail()

    def test_mode_noise_rapid_transition_and_crop(self):
        scene = Scene()
        def see(phase, t, **fields):
            return scene.observe(dict(scene=phase, confidence=.98, evidence='visible', **fields), t)
        self.assertTrue(see('playing', 1))
        self.assertFalse(see('desktop', 1.2))
        self.assertFalse(see('playing', 1.4))
        self.assertTrue(see('paused', 1.5))
        self.assertTrue(see('playing', 1.6, game_crop=[0, 0, 500, 500]))
        self.assertTrue(see('playing', 1.7, game_crop=[500, 500, 1000, 1000]))
        self.assertFalse(see('playing', 1.8, game_crop=[501, 501, 1000, 1000]))
        self.assertEqual(map_action(self.click, scene.crop)['x'], 750)
        self.assertFalse(see('desktop', 2))
        self.assertTrue(see('desktop', 3))

    async def test_failed_reconnect_cannot_restart_mic(self):
        r = self.run_task
        events = []
        self.device.cancelled.is_set = Mock(return_value=False)
        chat = Conversation(None, self.device, lambda *event: events.append(event))
        chat._listen = lambda epoch: asyncio.Event().wait()
        chat.set_voice(True)
        r.on_human = chat.wait_for_human

        @asynccontextmanager
        async def connect():
            chat.set_voice(True)
            self.assertIsNone(chat.mic)
            raise ConnectionError
            yield

        r.reconnect = connect
        async with AsyncExitStack() as stack:
            t = asyncio.create_task(r._let_user_act('manual', stack))
            async with asyncio.timeout(1):
                while chat.pending_human is None:
                    await asyncio.sleep(0)
            chat.handled(chat.intervention_id)
            with self.assertRaises(ConnectionError):
                await t
        self.assertNotIn(('resume',), events)
        self.assertIsNone(chat.mic)

    async def test_disconnect_commits_local_execution_before_ack(self):
        r = self.run_task
        self.ws.send_json.side_effect = ConnectionResetError
        with self.assertRaises(ConnectionResetError):
            await self.fire(action_id='once')
        self.assertEqual(r.guard.attempts, 1)
        self.assertFalse(r.history[-1]['ack_delivered'])
        self.ws.send_json.side_effect = None
        r.version += 1
        self.assertEqual((await self.fire(action_id='once'))['effect'], 'duplicate')
        self.device.assert_awaited_once()

    async def test_false_positive_planner_votes_are_insufficient(self):
        r = self.run_task
        await self.fire()
        for bad in [dict(evidence='计时器变化'), dict(before='timer 1', after='timer 2'),
                    dict(before='', after='changed'), dict(before='same', after='same')]:
            await r._guidance(self.ws, await self.proof(**bad))
            self.assertEqual(r.guard.attempts, 1)

    def test_alternating_weak_pairs_need_dwell(self):
        s = Scene()
        phases = ['playing', 'playing', 'desktop', 'desktop'] * 2
        flips = [s.observe(dict(scene=p, confidence=.7), i/10) for i, p in enumerate(phases)]
        self.assertEqual(sum(flips), 1)
        self.assertTrue(s.observe(dict(scene='desktop', confidence=.7), 2))

    async def test_no_sensitive_effects_in_trace(self):
        with TemporaryDirectory() as folder:
            with task_trace(folder, 'text'):
                await self.fire()
                await self.run_task._guidance(self.ws, await self.proof())
            data = next(Path(folder).glob('*.jsonl')).read_text()
            self.assertIn(BUILD_ID, data)
            self.assertIn('effect_verified', data)
            self.assertNotIn('private', data)
            self.assertNotIn('target panel', data)

    async def test_continue_with_new_directive_interrupts_fast_brain(self):
        r = self.run_task
        r.directive = '双击桌面上的费用中心.html'
        # Same directive on continue -> no unnecessary interrupt
        await r._guidance(self.ws, dict(decision='continue', directive='双击桌面上的费用中心.html'))
        interrupts = [c.args[0] for c in self.ws.send_json.await_args_list if c.args[0].get('type') == 'interrupt']
        self.assertEqual(len(interrupts), 0)
        # New stage directive on continue -> MUST push updated directive to fast brain
        await r._guidance(self.ws, dict(decision='continue', reply='费用中心已打开', directive='打开行程记录.txt查看两趟车凭证'))
        interrupts = [c.args[0] for c in self.ws.send_json.await_args_list if c.args[0].get('type') == 'interrupt']
        self.assertEqual(len(interrupts), 1)
        self.assertIn('打开行程记录.txt查看两趟车凭证', interrupts[-1]['hint'])

    async def test_overlay_blocked_first_transient_and_repeated_escalates(self):
        r = self.run_task
        self.device.return_value = dict(ok=False, error='overlay_blocked')
        ack1 = await self.fire()
        self.assertEqual(ack1['effect'], 'rejected')
        self.assertIn('悬浮窗', ack1.get('detail', ''))
        # 1st overlay_blocked triggers avoid_pointer on UI, so it should not burn denied budget or hold the target.
        self.assertEqual(r.guard.denied, 0)
        self.assertFalse(r.guard.rejects(self.click))
        self.assertEqual(r.overlay_blocks, 1)
        # Repeated overlay_blocked escalates and produces a clear pause message.
        await self.fire()
        await self.fire()
        self.assertEqual(r.overlay_blocks, 3)
        self.assertEqual(r.guard.denied, 2)
        self.assertTrue(r.monitor.ready.is_set())
        self.assertEqual(r.monitor.trigger['reason'], 'overlay_blocked')
        outcome, reason = r._pause('correction')
        self.assertEqual(outcome, 'need_human')
        self.assertIn('悬浮窗', reason)
        # A subsequent successful click resets overlay_blocks.
        self.device.return_value = dict(ok=True)
        await self.fire()
        self.assertEqual(r.overlay_blocks, 0)

    async def test_unsupported_esc_key_gives_detail_and_wakes_slow_brain(self):
        r = self.run_task
        self.device.return_value = dict(ok=False, error='unsupported_key')
        ack = await self.fire(dict(action='hotkey', keys='esc'))
        self.assertEqual(ack['effect'], 'rejected')
        self.assertIn('Esc', ack.get('detail', ''))
        self.assertIn('Esc', r.history[-1].get('detail', ''))
        self.assertTrue(r.monitor.ready.is_set())
        self.assertEqual(r.monitor.trigger['reason'], 'unsupported_key')
        self.assertEqual(r.monitor.trigger['key'], 'esc')
        outcome, reason = r._pause('correction')
        self.assertEqual(outcome, 'need_human')
        self.assertIn('Esc', reason)
