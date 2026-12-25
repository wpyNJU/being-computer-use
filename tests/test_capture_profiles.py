"""Exercise real JPEG capture with a synthetic 2x display and an in-memory wire."""

import asyncio
import io
import time
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock, patch

from PIL import Image

from being_cu.brain import Run, resolve
from being_cu.desktop import Desktop
from being_cu.runtime import Devices
from being_cu.wire import HEADER, GatewayError


DISPLAY = dict(left=-1600, top=24, width=1600, height=1000)
CROP = (200, 120, 800, 920)


class CaptureProfiles(IsolatedAsyncioTestCase):
    def setUp(self):
        def grab(region):
            # The monitor is measured in points, while a filtered grab returns pixels.
            return Image.new("RGB", (region["width"] * 2, region["height"] * 2), "green")

        self.desktop = Desktop()
        self.desktop._screen = SimpleNamespace(monitors=[{}, DISPLAY], close=Mock())
        self.desktop.filtered_capture = Mock(side_effect=grab)
        self.wire = SimpleNamespace(model="synthetic", plan=AsyncMock(return_value={"decision": "continue"}))
        reference = io.BytesIO()
        Image.new("RGB", (8, 8)).save(reference, "JPEG", quality=85)
        with Image.open(reference) as jpeg:
            self.quality_85 = jpeg.quantization

    async def device(self, method, *args):
        self.assertEqual(method, "capture")
        return await asyncio.to_thread(self.desktop.capture, *args)

    def runner(self, mode):
        intent = dict(scene="playing", confidence=1, evidence="active", game_crop=CROP)
        return Run(self.wire, self.device, Mock(), "检查画面", intent if mode == "game" else {})

    def assert_jpeg(self, data, size):
        with Image.open(io.BytesIO(data)) as jpeg:
            jpeg.load()
            self.assertEqual(jpeg.format, "JPEG")
            self.assertEqual(jpeg.size, size)
            self.assertEqual(jpeg.quantization, self.quality_85)

    def test_small_crop_is_never_upscaled(self):
        data, width, height = self.desktop.capture(768, (100, 100, 200, 300))
        self.assertEqual((width, height), (1600, 1000))
        self.assert_jpeg(data, (320, 400))

    async def test_capture_trace_separates_encoded_size_from_display_and_requested_width(self):
        with patch("being_cu.runtime.Desktop", return_value=self.desktop):
            devices = Devices(Mock())
        self.addAsyncCleanup(devices.close)
        with patch("being_cu.runtime.trace") as trace:
            data, _, _ = await devices("capture", 768, (100, 100, 200, 300))
        self.assert_jpeg(data, (320, 400))
        trace.assert_called_once()
        self.assertEqual(trace.call_args.args, ("capture",))
        fields = trace.call_args.kwargs
        self.assertEqual((fields["width"], fields["height"], fields["max_width"]), (1600, 1000, 1024))
        self.assertEqual((fields["jpeg_width"], fields["jpeg_height"], fields["jpeg_quality"]), (320, 400, 85))
        self.assertEqual(fields["jpeg_bytes"], len(data))
        self.assertNotIn(data, fields.values())

    async def test_execution_profiles_keep_monitor_coordinates_on_the_wire(self):
        game_region = dict(left=-1280, top=144, width=960, height=800)
        for mode, region, size in (("office", DISPLAY, (1280, 800)), ("game", game_region, (768, 640))):
            with self.subTest(mode=mode):
                runner = self.runner(mode)
                # Stop the producer immediately after it hands off the first packet.
                ws = SimpleNamespace(send_json=AsyncMock(), send_bytes=AsyncMock(side_effect=StopAsyncIteration))
                with self.assertRaises(StopAsyncIteration):
                    await runner._frames(ws)
                self.desktop.filtered_capture.assert_called_with(region)
                (start,) = ws.send_json.await_args.args
                self.assertEqual((start["type"], start["mode"]), ("start_task", mode))
                self.assertEqual((start["screen_width"], start["screen_height"]), (1600, 1000))
                (data,) = ws.send_bytes.await_args.args
                self.assertEqual(HEADER.unpack_from(data), (1, 1, 1600, 1000, 1, 0))
                self.assert_jpeg(data[HEADER.size:], size)

    async def test_intent_uses_1440_wide_full_screen_only_when_enabled(self):
        await resolve(self.wire, self.device, [], "text", "检查画面", False)
        self.desktop.filtered_capture.assert_not_called()
        await resolve(self.wire, self.device, [], "text", "检查画面", True)
        self.desktop.filtered_capture.assert_called_once_with(DISPLAY)
        kind, _, _, image = self.wire.plan.await_args.args
        self.assertEqual(kind, "intent")
        self.assert_jpeg(image, (1440, 900))

    async def check_plan(self, mode, ages, expected_refs):
        runner = self.runner(mode)
        now = time.monotonic()
        runner.samples = {seq: now - age for seq, age in ages.items()}
        runner.seq = max(ages)
        self.desktop.filtered_capture.reset_mock()
        self.wire.plan.reset_mock()
        with patch("being_cu.brain.asyncio.sleep", new=AsyncMock()):
            await runner._plan()
        self.desktop.filtered_capture.assert_called_once_with(DISPLAY)
        self.wire.plan.assert_awaited_once()
        kind, _, context, latest = self.wire.plan.await_args.args
        self.assertEqual(kind, "plan")
        self.assert_jpeg(latest, (1280, 800))
        refs = self.wire.plan.await_args.kwargs.get("frame_seqs", ())
        self.assertEqual(list(refs), expected_refs)
        self.assertIn("全屏", context["view"])
        if expected_refs:
            self.assertIn("最后", context["view"])
            self.assertIn("最新", context["view"])
        self.assertEqual(context["reference_crop"], CROP if expected_refs and mode == "game" else None)

    async def test_plan_pairs_earlier_execution_frame_with_a_fresh_full_desktop(self):
        for mode in ("office", "game"):
            with self.subTest(mode=mode):
                # The gateway places cached references before explicit images.
                await self.check_plan(mode, {17: 0.6, 18: 0.34, 19: 0.12, 20: 0.01}, [18])
        # A two-second-old image is still valid for an office action, but not for a game.
        await self.check_plan("office", {14: 2.0, 20: 0.01}, [14])

    async def test_gateway_eviction_retries_once_with_the_same_new_full_desktop_only(self):
        runner = self.runner("game")
        now = time.monotonic()
        runner.seq = 20
        runner.samples = {18: now - 0.34, 20: now - 0.01}
        self.wire.plan.side_effect = [GatewayError(dict(code="FRAME_EXPIRED"), planning=True), {"decision": "wait"}]
        with patch("being_cu.brain.asyncio.sleep", new=AsyncMock()):
            result = await runner._plan()
        self.assertEqual(result["decision"], "wait")
        self.desktop.filtered_capture.assert_called_once_with(DISPLAY)
        first, retry = self.wire.plan.await_args_list
        self.assertEqual(list(first.kwargs["frame_seqs"]), [18])
        self.assertEqual(first.args[2]["reference_crop"], CROP)
        self.assertFalse(retry.kwargs.get("frame_seqs"))
        self.assertIsNone(retry.args[2]["reference_crop"])
        (latest,) = retry.args[3:]
        self.assertIs(latest, first.args[3])
        self.assert_jpeg(latest, (1280, 800))

    async def test_plan_uses_only_the_new_full_desktop_without_a_valid_reference(self):
        for mode, age_limit in (("game", 1.5), ("office", 15.0)):
            for ages in (
                {20: 0.01},                           # Only one cached frame
                {19: 0.1, 20: 0.01},                 # Too close in time
                {6: 0.34, 20: 0.01},                 # Too close to cache eviction
                {19: age_limit + 0.1, 20: 0.01},    # Outside the mode's time limit
            ):
                with self.subTest(mode=mode, ages=ages):
                    await self.check_plan(mode, ages, [])

    def test_resolution_tiers_scale_capture_width(self):
        for tier, expected_full, expected_detail in (
            ("low", (768, 480), (960, 600)),
            ("medium", (960, 600), (1080, 675)),
            ("high", (1280, 800), (1440, 900)),
        ):
            with self.subTest(tier=tier):
                self.desktop.resolution = tier
                full_data, _, _ = self.desktop.capture(960)
                detail_data, _, _ = self.desktop.capture(1080)
                with Image.open(io.BytesIO(full_data)) as img:
                    self.assertEqual(img.size, expected_full)
                with Image.open(io.BytesIO(detail_data)) as img:
                    self.assertEqual(img.size, expected_detail)
