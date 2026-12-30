"""Repetition signatures use synthetic mapped actions only."""

import builtins
import io
import subprocess
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image, ImageDraw

from being_cu.repetition import ProgressMonitor, RepetitionDetector, images_visually_same


class RepetitionTests(unittest.TestCase):
    def setUp(self):
        self.detector = RepetitionDetector()

    def step(self, kind, *, ok=True, mode="office", **fields):
        return self.detector.observe(dict(action=kind, **fields), dict(ok=ok), mode=mode)

    def test_click_across_observations_and_grid_boundary(self):
        self.assertIsNone(self.step("click", x=499, y=398))
        self.assertIsNone(self.step("move", x=600, y=302))
        self.assertIsNone(self.step("wait"))
        self.assertIsNone(self.step("zoom", ok=False))
        self.assertEqual(self.step("click", x="503", y=402),
                         dict(reason="same_area", count=2, x=503, y=402))
        self.assertIsNone(self.step("click", x=526, y=405))  # Outside the original target.
        self.assertIsNone(self.step("right_click", x=526, y=405))
        self.assertIsNone(self.step("click", x=526, y=405))
        self.assertIsNone(self.step("scroll", delta_y=-4))
        self.assertIsNone(self.step("click", x=526, y=405))

    def test_cycle_lengths_and_pointer_jitter(self):
        for pattern, period in (("AAAA", 1), ("ABABAB", 2), ("ABCABC", 3)):
            with self.subTest(pattern=pattern):
                self.detector = RepetitionDetector()
                for i, letter in enumerate(pattern):
                    x = {"A": 100, "B": 300, "C": 500}[letter]
                    signal = self.step("click", x=x + i, y=300)
                    if i + 1 < len(pattern):
                        self.assertNotEqual((signal or {}).get("reason"), "cycle")
                self.assertEqual(signal, dict(reason="cycle", period=period, count=len(pattern)))

    def test_distinct_text_and_keys(self):
        for n in range(4):
            self.assertIsNone(self.step("type", text=f"private text {n}"))
        for key in ("left", "right", "down", "up"):
            self.assertIsNone(self.step("hotkey", keys=key))
        for key in ("left", "left_arrow", ["left"], "arrowleft"):
            signal = self.step("hotkey", keys=key)
        self.assertEqual(signal, dict(reason="cycle", count=4, period=1))
        for _ in range(4):
            signal = self.step("type", text="private text")
        self.assertEqual(signal, dict(reason="cycle", count=4, period=1))
        self.assertNotIn("private", repr(self.detector.recent))

    def test_scroll_direction_and_drag_endpoints(self):
        for dy in (-3, 4, -5, 4, -5):
            self.assertIsNone(self.step("scroll", delta_y=dy))
        self.assertEqual(self.step("scroll", delta_y=3), dict(reason="cycle", period=2, count=6))
        for y in range(0, 500, 100):
            self.assertIsNone(self.step("drag", x=50, y=70, x2=50, y2=y))

    def test_rejections_do_not_count_as_clicks(self):
        self.assertIsNone(self.step("click", x=200, y=250))
        self.assertIsNone(self.step("click", x=200, y=250, ok=False))
        self.assertIsNone(self.step("wait"))
        self.assertEqual(self.step("type", ok=False), dict(reason="failures", count=2))
        self.assertIsNone(self.step("click", x=200, y=250))
        self.assertIsNone(self.step("hotkey", ok=False))

    def test_game_controls_and_observation_do_not_prompt_corrections(self):
        for kind in ("wait", "zoom", "move", "key_down", "key_hold", "key_up", "hotkey"):
            for _ in range(8):
                self.assertIsNone(self.step(kind, mode="game", keys="left", x=300, y=450))
        self.assertIsNone(self.step("click", mode="game", x=400, y=550))
        self.assertEqual(self.step("click", mode="game", x=400, y=550)["reason"], "same_area")

    def test_defensive_against_malformed_input(self):
        for x in (None, float("inf"), "private", 10**400, False, [], {}):
            self.assertIsNone(self.step("click", x=x, y=450))
        self.assertIsNone(self.step("key_up", keys="all"))
        self.assertIsNone(self.step("type", text=[]))


class ProgressTests(unittest.TestCase):
    def setUp(self):
        self.monitor = ProgressMonitor()
        self.monitor.frame(b"initial", time.monotonic())

    def click(self, step, *, mode="office", during=None):
        record = {}
        before = self.monitor.previous
        if during:
            self.monitor.frame(during, time.monotonic())
        self.monitor.observe(dict(action="click", x=100 * step, y=400), dict(ok=True), record,
                             before=before, mode=mode, step=step, seq=step)
        return record

    def test_only_post_ack_frame_counts_and_baseline_precedes_click(self):
        started = time.monotonic() - 1
        record = self.click(1, during=b"new")
        self.monitor.frame(b"old", started)
        self.assertNotIn("effect", record)
        self.monitor.frame(b"new", time.monotonic())
        self.assertEqual(record["effect"], "changed_unverified")
        self.assertEqual(self.monitor.unchanged, 0)

    def test_two_unchanged_actions_trigger_check_with_cooldown(self):
        with patch("being_cu.repetition.time.monotonic", return_value=20) as clock:
            for step in (1, 2):
                record = self.click(step)
                self.monitor.frame(b"initial", time.monotonic())
                self.assertEqual(record["effect"], "unchanged")
                self.assertEqual(self.monitor.ready.is_set(), step == 2)
            self.assertEqual(self.monitor.trigger, dict(reason="unchanged", step=2, frame_seq=2, count=2))
            self.monitor.ready.clear()
            for step, offset in ((3, 2.4), (4, 2.5)):
                clock.return_value = 20 + offset
                self.click(step)
                self.monitor.frame(b"initial", time.monotonic())
                self.assertEqual(self.monitor.ready.is_set(), step == 4)

    def test_missing_frame_breaks_streak_and_game_ignores_identical_frames(self):
        self.click(1)
        self.monitor.frame(b"initial", time.monotonic())
        self.click(2)
        self.click(3)
        self.monitor.frame(b"initial", time.monotonic())
        self.assertEqual(self.monitor.unchanged, 1)
        for step in (4, 5, 6):
            self.click(step, mode="game")
            self.monitor.frame(b"initial", time.monotonic())
        self.assertFalse(self.monitor.ready.is_set())
        self.assertEqual(self.monitor.unchanged, 0)


class VisualDiffTests(unittest.TestCase):
    @staticmethod
    def _jpeg(color=(40, 40, 40), patch_box=None, patch_color=(240, 240, 240), quality=85) -> bytes:
        im = Image.new("RGB", (320, 180), color)
        if patch_box is not None:
            ImageDraw.Draw(im).rectangle(patch_box, fill=patch_color)
        buf = io.BytesIO()
        im.save(buf, "JPEG", quality=quality)
        return buf.getvalue()

    def test_pure_pillow_visual_diff_without_importing_numpy(self):
        base = self._jpeg(quality=85)
        reencoded = self._jpeg(quality=80)
        local_change = self._jpeg(patch_box=(150, 80, 175, 105))
        far_change = self._jpeg(patch_box=(0, 0, 12, 12))

        real_import = builtins.__import__

        def guard_import(name, *args, **kwargs):
            if name == "numpy" or name.startswith("numpy."):
                raise AssertionError("images_visually_same must not import numpy")
            return real_import(name, *args, **kwargs)

        with patch("builtins.__import__", side_effect=guard_import):
            self.assertTrue(images_visually_same(base, base))
            self.assertTrue(images_visually_same(base, reencoded, (500.0, 500.0)))
            self.assertFalse(images_visually_same(base, local_change, (500.0, 500.0)))
            self.assertTrue(images_visually_same(base, far_change, (500.0, 500.0)))
            self.assertFalse(images_visually_same(base, self._jpeg(color=(90, 90, 90))))
            self.assertFalse(images_visually_same(b"raw-a", b"raw-b"))

    @unittest.skipUnless(sys.platform == "win32", "Windows synchronous stdin pipe deadlock regression")
    def test_windows_blocked_stdin_pipe_does_not_deadlock(self):
        """Regression test for Windows stdin-pipe lock vs lazy numpy/OpenBLAS DllMain deadlock."""
        repo_root = str(Path(__file__).resolve().parents[1])
        child = (
            "import ctypes, io, msvcrt, os, sys, threading, time\n"
            f"sys.path.insert(0, {repo_root!r})\n"
            "from PIL import Image\n"
            "from being_cu.repetition import images_visually_same\n"
            "def _jpeg(c):\n"
            "    b = io.BytesIO(); Image.new('RGB', (320, 180), c).save(b, 'JPEG', quality=85); return b.getvalue()\n"
            "j1, j2 = _jpeg((30, 30, 30)), _jpeg((210, 210, 210))\n"
            "fd = msvcrt.open_osfhandle(ctypes.windll.kernel32.GetStdHandle(-10), os.O_BINARY)\n"
            "reader = os.fdopen(fd, 'rb', 0)\n"
            "eof = threading.Event()\n"
            "def _listen():\n"
            "    reader.readline(512)\n"
            "    eof.set()\n"
            "threading.Thread(target=_listen, daemon=True).start()\n"
            "time.sleep(0.15)\n"
            "assert not eof.is_set(), 'stdin pipe closed prematurely'\n"
            "res = []\n"
            "t = threading.Thread(target=lambda: res.append(images_visually_same(j1, j2, (500.0, 500.0))), daemon=True)\n"
            "t.start(); t.join(5.0)\n"
            "assert not t.is_alive(), 'images_visually_same deadlocked with blocked stdin pipe'\n"
            "assert not eof.is_set(), 'stdin pipe was not held blocked during call'\n"
            "assert res == [False], f'unexpected result: {res}'\n"
            "assert 'numpy' not in sys.modules, 'numpy was unexpectedly imported'\n"
            "os._exit(0)\n"
        )
        proc = subprocess.Popen(
            [sys.executable, "-c", child],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            proc.wait(timeout=10)
            out = proc.stdout.read() if proc.stdout else ""
            err = proc.stderr.read() if proc.stderr else ""
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
            self.fail("Child process deadlocked while calling images_visually_same with blocked stdin pipe")
        finally:
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                if stream is not None:
                    stream.close()
        self.assertEqual(proc.returncode, 0, msg=f"stderr={err!r} stdout={out!r}")
