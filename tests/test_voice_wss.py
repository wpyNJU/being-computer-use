"""Run the microphone and the Doubao SAUC adapter against a loopback-only test server."""

import asyncio
import gzip
import json
import struct
import sys
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, Mock, patch

from aiohttp import ClientSession, WSMsgType, web
from aiohttp.test_utils import TestServer

from being_cu.asr import MAX_RESPONSE, Transcriber, _recent_context, _response
from being_cu.config import ASR_WS_EXAMPLE, UserError, normalized
from being_cu.voice import Segments, listen

TOKEN = "synthetic-sauc-test-key"
AUDIO = bytes.fromhex("11 20 01 00")
LAST_AUDIO = bytes.fromhex("11 22 01 00")


def result_frame(seq, payload):
    head = bytes.fromhex("11 93 11 00" if seq < 0 else "11 91 11 00")
    body = gzip.compress(json.dumps(payload).encode())
    return head + struct.pack(">iI", seq, len(body)) + body


def response(seq, text):
    return result_frame(seq, {"result": {"text": text}})


def service_error(code):
    body = gzip.compress(json.dumps({"message": TOKEN}).encode())
    return bytes.fromhex("11 f0 11 00") + struct.pack(">II", code, len(body)) + body


class RecognitionTests(TestCase):
    def test_no_dialogue_or_execution_credentials_used(self):
        for url in (ASR_WS_EXAMPLE, "wss://openspeech.bytedance.com/api/v3/sauc/bigmodel_async",
                    "wss://host.test/v1/realtime/user"):
            config = {"asr_url": url, "fast_key": TOKEN, "asr_key": ""}
            with self.subTest(url=url), self.assertRaises(UserError):
                Transcriber(None, config).check()

    def test_final_bit_without_sequence_and_uncompressed_json(self):
        body = json.dumps({"result": {"text": "测试"}}).encode()
        self.assertEqual(_response(bytes.fromhex("11 92 10 00") + struct.pack(">I", len(body)) + body), "测试")
        self.assertIsNone(_response(response(1, "临时")))

    def test_empty_finals_finish_the_utterance_without_a_command(self):
        for payload in (
            {"result": {}}, {"audio_info": {"duration": 380}},
            {"result": {"additions": {"duration": "380"}}}, {"result": []},
            {"result": {"text": "  "}},
        ):
            with self.subTest(payload=payload):
                self.assertIsNone(_response(result_frame(1, payload)))
                self.assertEqual(_response(result_frame(-2, payload)), "")

    def test_non_string_final_text_is_malformed(self):
        for value in (None, 123, False, [], {"text": "不要执行"}):
            with self.subTest(value=value), self.assertRaises(UserError):
                _response(response(-1, value))

    def test_error_markers_override_even_a_nonempty_transcript(self):
        for fields in ({"error": TOKEN}, {"code": 45000001}):
            with self.assertRaises(UserError) as caught:
                _response(result_frame(-1, {**fields, "result": {"text": "不要执行"}}))
            self.assertNotIn(TOKEN, str(caught.exception))

    def test_truncated_invalid_or_oversized_responses_are_never_commands(self):
        oversized = gzip.compress(b" " * (MAX_RESPONSE + 1))
        for frame in (b"", response(-1, "草稿")[:-1], bytes.fromhex("11 93 11 00 00 00 00 01"),
                      bytes.fromhex("11 92 11 00") + struct.pack(">I", len(oversized)) + oversized,
                      bytes.fromhex("11 92 11 00 00 00 00 01 ff")):
            with self.assertRaises(UserError):
                _response(frame)

    def test_long_utterance_streaming_preserves_original_segment_boundaries(self):
        chunks = [struct.pack("<320h", *([value] * 320)) for value in [0] * 18 + [1250] * 1020 + [0] * 40]
        whole, live = Segments(), Segments()
        wavs = [s for block in chunks if (s := whole.push(block))]
        turns, pending = [], bytearray()
        for block in chunks:
            packet = live.feed(block, streaming=True)
            if packet:
                pcm, final = packet
                self.assertTrue(0 < len(pcm) <= 6400)
                pending.extend(pcm)
                if final:
                    turns.append(bytes(pending))
                    pending.clear()
        self.assertEqual(len(turns), 2)
        self.assertEqual(turns, wavs)
        self.assertFalse(pending)


class SaucAuthTest(IsolatedAsyncioTestCase):
    async def headers_for(self, url):
        # No real socket, credentials, audio source or endpoint access.
        http = SimpleNamespace(ws_connect=AsyncMock(side_effect=ConnectionError))
        config = {"asr_url": url, "asr_key": TOKEN, "fast_key": "synthetic-execution-only"}
        with self.assertRaises(UserError):
            await Transcriber(http, config).stream(None)
        http.ws_connect.assert_awaited_once()
        self.assertEqual(http.ws_connect.await_args.args, (url,))
        headers = http.ws_connect.await_args.kwargs["headers"]
        self.assertNotIn(config["fast_key"], str(headers))
        return headers

    async def test_being_proxy_uses_only_the_dedicated_bearer_token(self):
        url = ASR_WS_EXAMPLE.format(being_id="abc-12")
        self.assertEqual(url, "wss://101.132.86.87/voice/abc-12/api/v3/sauc/bigmodel_async")
        headers = await self.headers_for(url)
        self.assertEqual(headers["Authorization"], f"Bearer {TOKEN}")
        self.assertNotIn("X-Api-Key", headers)

    async def test_other_wss_routes_keep_api_key_authentication(self):
        for url in (
            "wss://openspeech.bytedance.com/api/v3/sauc/bigmodel_async",
            "wss://101.132.86.87.example.test/voice/abc-12/api/v3/sauc/bigmodel_async",
            "wss://101.132.86.87/api/v3/sauc/bigmodel_async",
        ):
            with self.subTest(url=url):
                headers = await self.headers_for(url)
                self.assertEqual(headers["X-Api-Key"], TOKEN)
                self.assertNotIn("Authorization", headers)

    async def test_missing_being_id_or_token_never_opens_a_socket(self):
        for url, key in (
            (ASR_WS_EXAMPLE, TOKEN),
            (ASR_WS_EXAMPLE.format(being_id=""), TOKEN),
            (ASR_WS_EXAMPLE.format(being_id="abc-12"), ""),
        ):
            with self.subTest(url=url):
                http = SimpleNamespace(ws_connect=AsyncMock(side_effect=ConnectionError))
                config = {"asr_url": url, "asr_key": key, "fast_key": "synthetic-execution-only"}
                with self.assertRaises(UserError) as caught:
                    await Transcriber(http, config).stream(None)
                http.ws_connect.assert_not_called()
                self.assertNotIn(TOKEN, str(caught.exception))


class SaucVoiceTest(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.connections = asyncio.Queue()
        self.submissions = asyncio.Queue()
        self.reject_next = None

        async def recognize(request):
            if self.reject_next:
                status, self.reject_next = self.reject_next, None
                return web.Response(status=status, text=TOKEN)
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            turn = SimpleNamespace(
                ws=ws, headers=request.headers, packets=asyncio.Queue(), closed=asyncio.Event()
            )
            self.connections.put_nowait(turn)
            try:
                async for frame in ws:
                    turn.packets.put_nowait(frame)
            finally:
                turn.closed.set()
            return ws

        app = web.Application()
        app.router.add_get("/api/v3/sauc/bigmodel_async", recognize)
        server = TestServer(app, host="127.0.0.1")
        await server.start_server()
        self.addAsyncCleanup(server.close)
        http = await self.enterAsyncContext(ClientSession())
        url = str(server.make_url("/api/v3/sauc/bigmodel_async").with_scheme("ws"))
        config = normalized({"asr_url": url, "asr_key": TOKEN, "asr_model": "whisper-1"})

        started = asyncio.Event()
        self.mic = Mock()
        self.mic.start.side_effect = started.set
        sd = SimpleNamespace(
            RawInputStream=Mock(return_value=self.mic),
            query_devices=lambda kind: {"default_samplerate": 48000},
        )
        self.enterContext(patch.dict(sys.modules, sounddevice=sd))
        self.emitted = Mock()
        self.listener = asyncio.create_task(listen(
            Transcriber(http, config), self.emitted, lambda *args: self.submissions.put_nowait(args), vad=None
        ))
        self.addAsyncCleanup(self.stop)
        await asyncio.wait_for(started.wait(), 2)
        options = sd.RawInputStream.call_args.kwargs
        self.assertEqual((options["dtype"], options["channels"]), ("int16", 1))
        self.assertEqual((options["samplerate"], options["blocksize"]), (16000, 320))
        self.callback = options["callback"]

    async def stop(self):
        if not self.listener.done():
            self.listener.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(self.listener, 2)

    def feed(self, sample, count):
        block = struct.pack("<h", sample) * 320
        for _ in range(count):
            self.callback(block, 320, None, None)

    async def packet(self, turn):
        frame = await asyncio.wait_for(turn.packets.get(), 2)
        self.assertEqual(frame.type, WSMsgType.BINARY)
        header, size = struct.unpack(">4sI", frame.data[:8])
        self.assertEqual(size, len(frame.data) - 8)
        return header, gzip.decompress(frame.data[8:])

    async def speak(self, sample=-1600):
        self.feed(sample, 15)
        turn = await asyncio.wait_for(self.connections.get(), 2)
        self.assertEqual(turn.headers.get("X-Api-Key"), TOKEN)
        self.assertEqual(turn.headers.get("X-Api-Resource-Id"), "volc.seedasr.sauc.duration")
        self.assertNotIn("Authorization", turn.headers)
        head, payload = await self.packet(turn)
        self.assertEqual(head, bytes.fromhex("11 10 11 00"))
        self.assertNotIn(TOKEN.encode(), payload)
        config = json.loads(payload)
        for key, value in {"format": "pcm", "rate": 16000, "bits": 16, "channel": 1}.items():
            self.assertEqual(config["audio"][key], value)
        self.assertEqual(config["request"]["model_name"], "bigmodel")
        await turn.ws.send_bytes(response(1, ""))

        pcm = bytearray()
        while True:
            head, chunk = await self.packet(turn)
            self.assertIn(head, (AUDIO, LAST_AUDIO))
            if not pcm:
                # A speech packet should arrive before the pause that ends this turn.
                self.assertEqual(head, AUDIO)
                self.feed(0, 40)
            pcm.extend(chunk)
            self.assertLessEqual(len(pcm), (20 + 15 + 40) * 640)
            if head == LAST_AUDIO:
                self.assertLessEqual(len(chunk), 6400)
                break
            self.assertEqual(len(chunk), 6400)  # 200 ms of mono PCM16, without a WAV header.
        voiced = struct.pack("<h", sample) * (15 * 320)
        prefix, matched, tail = pcm.partition(voiced)
        self.assertEqual(matched, voiced)
        self.assertEqual(prefix, bytes(len(prefix)))
        self.assertEqual(tail, bytes(len(tail)))
        return turn

    async def test_each_utterance_gets_one_connection_and_only_its_final_transcript(self):
        self.feed(0, 20)
        with self.assertRaises(TimeoutError):
            await asyncio.wait_for(self.connections.get(), 0.05)
        for sample, text in ((-1600, "打开文件"), (1800, "下一页")):
            turn = await self.speak(sample)
            await turn.ws.send_bytes(response(2, "不应执行的临时结果"))
            await turn.ws.send_bytes(response(-3, " " + text + " "))
            self.assertEqual(await asyncio.wait_for(self.submissions.get(), 2), (text, True))
            await asyncio.wait_for(turn.closed.wait(), 2)
            self.assertTrue(turn.packets.empty())
        await self.stop()
        self.mic.close.assert_called_once()
        self.assertTrue(self.connections.empty())
        self.assertTrue(self.submissions.empty())

    async def test_cancel_while_recognizing_closes_socket_and_microphone(self):
        turn = await self.speak()
        await turn.ws.send_bytes(response(2, "不要执行"))
        await self.stop()
        await asyncio.wait_for(turn.closed.wait(), 2)
        self.mic.close.assert_called_once()
        self.assertTrue(self.submissions.empty())

    def notices(self):
        return [call.args[2] for call in self.emitted.call_args_list if call.args[:2] == ("message", "system")]

    async def expect_next_command(self):
        # speak() checks the exact PCM as well, so leftover audio from the failed turn fails this test.
        turn = await self.speak(1800)
        await turn.ws.send_bytes(response(-2, "下一句"))
        self.assertEqual(await asyncio.wait_for(self.submissions.get(), 2), ("下一句", True))
        await asyncio.wait_for(turn.closed.wait(), 2)
        self.assertTrue(self.connections.empty())
        self.assertTrue(self.submissions.empty())
        self.assertFalse(self.listener.done())
        self.mic.close.assert_not_called()
        self.assertNotIn(TOKEN, str(self.emitted.mock_calls))

    async def test_disconnect_without_a_final_result_skips_only_this_utterance(self):
        turn = await self.speak()
        await turn.ws.send_bytes(response(2, "不要执行"))
        await turn.ws.close(message=TOKEN.encode())
        await self.expect_next_command()
        self.assertTrue(self.notices())

    async def test_mid_utterance_disconnect_discards_remaining_audio_through_last_packet(self):
        self.feed(-1600, 15)
        turn = await asyncio.wait_for(self.connections.get(), 2)
        await self.packet(turn)  # config
        self.assertEqual((await self.packet(turn))[0], AUDIO)
        await turn.ws.send_bytes(response(1, "不要执行"))
        await asyncio.wait_for(turn.ws.close(message=TOKEN.encode()), 2)
        self.feed(-1600, 30)  # Several more packets of this same utterance.
        self.feed(0, 40)
        await self.expect_next_command()
        self.assertTrue(self.notices())

    async def test_empty_results_and_silent_audio_do_not_execute_or_disable_listening(self):
        silence = service_error(45000002)
        for final in (
            result_frame(-3, {"audio_info": {"duration": 760}}),
            result_frame(-3, {"result": {}}),
            silence, silence, silence,  # Silence should not count towards the failure limit.
        ):
            turn = await self.speak()
            await turn.ws.send_bytes(response(2, "不要执行"))
            await turn.ws.send_bytes(final)
            await asyncio.wait_for(turn.closed.wait(), 2)
        await self.expect_next_command()

    async def test_success_resets_the_consecutive_failure_count(self):
        for code in (55000031, 45000081, 55000031):
            self.emitted.reset_mock()
            turn = await self.speak()
            await turn.ws.send_bytes(response(2, "不要执行"))
            await turn.ws.send_bytes(service_error(code))
            await self.expect_next_command()
            self.assertTrue(self.notices())

    async def test_three_consecutive_transient_errors_stop_listening(self):
        for code in (55000031, 45000081, 55000031):
            turn = await self.speak()
            await turn.ws.send_bytes(response(2, "不要执行"))
            await turn.ws.send_bytes(service_error(code))
            await asyncio.wait_for(turn.closed.wait(), 2)
        with self.assertRaises(UserError) as caught:
            await asyncio.wait_for(self.listener, 2)
        self.assertGreaterEqual(len(self.notices()), 2)
        self.assertNotIn(TOKEN, str(self.emitted.mock_calls))
        self.assertNotIn(TOKEN, str(caught.exception))
        self.assertTrue(self.submissions.empty())
        self.mic.close.assert_called_once()

    async def test_temporary_handshake_failure_discards_even_the_unsent_first_packet(self):
        self.reject_next = 503
        self.feed(-1600, 15)
        self.feed(0, 40)
        await self.expect_next_command()
        self.assertTrue(self.notices())

    async def test_unauthorized_handshake_stops_immediately(self):
        self.reject_next = 401
        self.feed(-1600, 15)
        self.feed(0, 40)
        with self.assertRaises(UserError) as caught:
            await asyncio.wait_for(self.listener, 2)
        self.assertIn("401", str(caught.exception))
        self.assertNotIn(TOKEN, str(caught.exception))
        self.assertNotIn(TOKEN, str(self.emitted.mock_calls))
        self.assertTrue(self.submissions.empty())
        self.mic.close.assert_called_once()

    async def test_service_error_does_not_leak_the_key_or_submit_a_partial(self):
        turn = await self.speak()
        await turn.ws.send_bytes(response(2, "不要执行"))
        await turn.ws.send_bytes(service_error(45000001))
        with self.assertRaises(UserError) as caught:
            await asyncio.wait_for(self.listener, 2)
        await asyncio.wait_for(turn.closed.wait(), 2)
        self.assertIn("45000001", str(caught.exception))
        self.assertNotIn(TOKEN, str(caught.exception))
        self.assertNotIn(TOKEN, str(self.emitted.mock_calls))
        self.assertTrue(self.submissions.empty())
        self.mic.close.assert_called_once()


class AsrContextTest(IsolatedAsyncioTestCase):
    def test_recent_context_bounds_and_cleans_turns(self):
        self.assertEqual(_recent_context(None), [])
        self.assertEqual(_recent_context(lambda: ["", "  ", None]), [])
        items = _recent_context(lambda: [f"turn-{i} " + ("x" * 250) for i in range(12)])
        self.assertEqual(len(items), 4)  # 4 * 200 == 800 char cap
        self.assertTrue(all(len(x) == 200 for x in items))
        self.assertTrue(items[0].startswith("turn-0 "))

    async def test_sauc_sends_dialog_ctx_without_hotwords(self):
        sent = []

        async def recognize(request):
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            async for frame in ws:
                if frame.type == WSMsgType.BINARY:
                    kind = frame.data[1] >> 4
                    flags = frame.data[1] & 15
                    body = gzip.decompress(frame.data[8:])
                    if kind == 1:
                        sent.append(json.loads(body))
                        await ws.send_bytes(response(1, ""))
                    elif kind == 2 and (flags & 2):
                        await ws.send_bytes(response(-1, "打开 GitHub"))
                        break
            return ws

        app = web.Application()
        app.router.add_get("/api/v3/sauc/bigmodel_async", recognize)
        server = TestServer(app, host="127.0.0.1")
        await server.start_server()
        self.addAsyncCleanup(server.close)
        http = await self.enterAsyncContext(ClientSession())
        url = str(server.make_url("/api/v3/sauc/bigmodel_async").with_scheme("ws"))
        config = normalized({"asr_url": url, "asr_key": TOKEN, "asr_model": "volc.seedasr.sauc.duration"})

        async def one_chunk():
            yield b"\x00" * 3200, True

        # Empty context omits corpus
        text = await Transcriber(http, config, context=lambda: []).stream(one_chunk())
        self.assertEqual(text, "打开 GitHub")
        self.assertTrue(sent[0]["request"]["enable_nonstream"])
        self.assertNotIn("corpus", sent[0]["request"])

        # Non-empty context sends serialized dialog_ctx JSON string without hotwords
        history = ["已打开 GitHub Trending 页面", "帮我看下 GitHub trending"]
        text = await Transcriber(http, config, context=lambda: history).stream(one_chunk())
        self.assertEqual(text, "打开 GitHub")
        corpus = sent[1]["request"]["corpus"]
        self.assertIsInstance(corpus["context"], str)
        ctx = json.loads(corpus["context"])
        self.assertEqual(ctx["context_type"], "dialog_ctx")
        self.assertEqual(ctx["context_data"], [{"text": history[0]}, {"text": history[1]}])
        self.assertNotIn("hotwords", ctx)

    async def test_connect_timeout_retries_once_and_preserves_audio(self):
        attempts = 0
        received_pcm = bytearray()

        async def recognize(request):
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            async for frame in ws:
                if frame.type == WSMsgType.BINARY:
                    kind = frame.data[1] >> 4
                    flags = frame.data[1] & 15
                    body = gzip.decompress(frame.data[8:])
                    if kind == 1:
                        await ws.send_bytes(response(1, ""))
                    elif kind == 2:
                        received_pcm.extend(body)
                        if flags & 2:
                            await ws.send_bytes(response(-1, "重试成功"))
                            break
            return ws

        app = web.Application()
        app.router.add_get("/api/v3/sauc/bigmodel_async", recognize)
        server = TestServer(app, host="127.0.0.1")
        await server.start_server()
        self.addAsyncCleanup(server.close)
        http = await self.enterAsyncContext(ClientSession())
        real_connect = http.ws_connect

        async def flaky_connect(*args, **kwargs):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise TimeoutError
            return await real_connect(*args, **kwargs)

        url = str(server.make_url("/api/v3/sauc/bigmodel_async").with_scheme("ws"))
        config = normalized({"asr_url": url, "asr_key": TOKEN, "asr_model": "volc.seedasr.sauc.duration"})
        pcm_payload = b"\x01\x02" * 1600

        async def one_chunk():
            yield pcm_payload, True

        with patch.object(http, "ws_connect", side_effect=flaky_connect):
            text = await Transcriber(http, config).stream(one_chunk())
        self.assertEqual(attempts, 2)
        self.assertEqual(text, "重试成功")
        self.assertEqual(bytes(received_pcm), pcm_payload)
