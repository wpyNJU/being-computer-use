"""Only temporary test records, synthetic messages and in-process tasks."""

import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from being_cu.asr import ASRError
from being_cu.diagnostics import KEEP_TASKS, record_asr_error, task_trace, trace
from being_cu.runtime import Conversation
from being_cu.wire import GatewayError


def read(path):
    return [json.loads(line) for line in path.read_text().splitlines()]


class TraceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory())) / "traces"

    def test_rotation_and_privacy(self):
        self.folder.mkdir()
        unrelated = self.folder / "task-manual.jsonl"
        unrelated.write_text("keep")
        for i in range(KEEP_TASKS + 3):
            with task_trace(self.folder, "text"):
                trace("step", step=i, action="type", text="private", message="private", keys="private",
                      goal="private", secret="private", image=b"private", key=1234, token="private")
        logs = [p for p in sorted(self.folder.glob("*.jsonl")) if p != unrelated]
        self.assertEqual(len(logs), 10)
        self.assertEqual(unrelated.read_text(), "keep")
        self.assertEqual([read(p)[1]["step"] for p in logs], list(range(3, KEEP_TASKS + 3)))
        for path in logs:
            if os.name != "nt":
                self.assertEqual(path.stat().st_mode & 0o077, 0)
            self.assertNotIn("private", path.read_text())
            self.assertNotIn("key", read(path)[1])
            self.assertEqual(read(path)[-1]["outcome"], "completed")

    async def test_trace_survives_cancellation_without_cross_turn_events(self):
        event = asyncio.Event()

        async def work():
            with task_trace(self.folder, "voice"):
                trace("test_wait")
                event.set()
                await asyncio.Future()

        background = asyncio.create_task(work())
        await event.wait()
        first = next(self.folder.iterdir())
        self.assertEqual(read(first)[-1]["event"], "test_wait")
        with task_trace(self.folder, "text"):
            trace("another_event")
            background.cancel()
            await asyncio.gather(background, return_exceptions=True)
        self.assertEqual(read(first)[-1]["outcome"], "cancelled")
        self.assertNotIn("another_event", first.read_text())

    def test_error_trace_keeps_only_normalized_errors(self):
        with self.assertRaises(GatewayError), task_trace(self.folder, "text"):
            raise GatewayError(dict(code="UPSTREAM_HTTP_ERROR", status=503, message="private"))
        path = next(self.folder.iterdir())
        self.assertNotIn("private", path.read_text())
        self.assertEqual(read(path)[-2]["code"], "UPSTREAM_HTTP_ERROR")
        self.assertIn("503", read(path)[-2]["error"]["description"])
        self.assertEqual(read(path)[-1]["outcome"], "failed")

    def test_recognition_failures_rotate_separately_and_never_store_payloads(self):
        exc = ASRError("private", stage="receive", code="service", transient=True, service_code=55000031)
        with task_trace(self.folder, "text"):
            for attempt in range(KEEP_TASKS + 3):
                record_asr_error(self.folder, exc, elapsed_ms=attempt, outcome="skipped",
                                 headers="private", text="private", audio=b"private")
            trace("still_controlling")
        logs = sorted(self.folder.glob("asr-*.jsonl"))
        self.assertEqual(len(logs), 10)
        self.assertEqual([read(p)[0]["elapsed_ms"] for p in logs], list(range(3, KEEP_TASKS + 3)))
        for path in logs:
            self.assertNotIn("private", path.read_text())
            row, = read(path)
            self.assertEqual((row["event"], row["stage"], row["service_code"], row["outcome"]),
                             ("asr_error", "receive", 55000031, "skipped"))
        task, = self.folder.glob("task-*.jsonl")
        self.assertEqual([r["event"] for r in read(task)], ["task_start", "still_controlling", "task_end"])

    async def test_pre_task_handshake_failure_has_its_own_trace(self):
        emit = Mock()
        chat = Conversation(Mock(), Mock(), emit, self.folder)
        error = ASRError("转写连接失败（HTTP 401）。", stage="connect", code="handshake", status=401)
        with patch("being_cu.runtime.voice.listen", side_effect=error):
            await chat._listen(chat.audio_epoch)
        emit.assert_any_call("voice", False)
        path, = self.folder.iterdir()
        row, = read(path)
        self.assertEqual((row["stage"], row["status"], row["code"], row["outcome"]),
                         ("connect", 401, "handshake", "stopped"))

    def test_unwritable_never_breaks_a_turn(self):
        self.folder.write_text("unrelated")
        warnings = []
        with task_trace(self.folder, "text", notify=warnings.append):
            trace("test")
        self.assertEqual(len(warnings), 1)
        self.assertEqual(self.folder.read_text(), "unrelated")
