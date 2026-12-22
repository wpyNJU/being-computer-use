"""Gate speech locally for streamed PCM or whole WAV uploads. No audio on disk."""

import asyncio
import io
import math
import struct
import time
import wave
from collections import deque

from .asr import ASRError
from .config import UserError
from .diagnostics import record_asr_error


MAX_CONSECUTIVE_FAILURES = 3


def to_pcm16k(pcm, rate):
    # Average each source interval for common 44.1/48 kHz input devices.
    if rate != 16000:
        samples = memoryview(pcm).cast("h")
        output = bytearray(2 * (len(samples) * 16000 // rate))
        start = 0
        for i in range(len(output) // 2):
            end = (i + 1) * rate // 16000
            struct.pack_into("<h", output, 2 * i, sum(samples[start:end]) // (end - start))
            start = end
        return bytes(output)
    return pcm


def to_wav(pcm, rate):
    pcm = to_pcm16k(pcm, rate)
    with io.BytesIO() as f:
        with wave.open(f, "wb") as w:
            w.setparams((1, 2, 16000, 0, "NONE", ""))
            w.writeframes(pcm)
        return f.getvalue()


class Segments:
    """20 ms blocks with pre-roll, adaptive noise estimate and a bounded tail."""

    def __init__(self):
        self.pre = deque(maxlen=12)
        self.parts = []
        self.noise = 65
        self.loud = self.silent = 0
        self.blocks = 0
        self.level = 0.0

    def push(self, chunk):
        packet = self.feed(chunk, streaming=False)
        return packet[0] if packet else None

    def feed(self, chunk, *, streaming):
        """Return (PCM, last) only after sufficient speech. Keep a nonempty final block."""
        samples = memoryview(chunk).cast("h")
        rms = math.sqrt(sum(x * x for x in samples) / max(1, len(samples)))
        self.level = min(1.0, rms / 3600)
        speech = rms > max(160, self.noise * 2.7)
        if not self.blocks:
            self.pre.append(chunk)
            if not speech:
                self.noise = min(480, 0.97 * self.noise + 0.03 * rms)
                self.loud = 0
                return
            self.loud += 1
            if self.loud < 3:
                return
            self.parts = list(self.pre)
            self.blocks = len(self.parts)
            self.pre.clear()
            return
        self.parts.append(chunk)
        self.blocks += 1
        self.silent = 0 if speech else self.silent + 1
        self.loud += int(speech)
        if self.silent >= 23 or self.blocks >= 1000:
            out = (b"".join(self.parts), True) if self.loud >= 7 else None
            self.blocks = self.loud = self.silent = 0
            self.parts.clear()
            return out
        if streaming and self.loud >= 7 and len(self.parts) >= 10:
            out = b"".join(self.parts[:10])
            del self.parts[:10]
            return out, False


async def listen(asr, emit, submit, *, trace_dir=None):
    import sounddevice as sd

    asr.check()
    loop = asyncio.get_running_loop()
    queue = asyncio.Queue(maxsize=200)
    streaming = asr.streaming
    turns = asyncio.Queue(maxsize=24 if streaming else 3)
    overload = False

    def enqueue(data):
        nonlocal overload
        if queue.full():
            overload = True
        else:
            queue.put_nowait(data)

    def callback(data, frames, timing, flags):
        loop.call_soon_threadsafe(enqueue, bytes(data))

    try:
        rate = int(sd.query_devices(kind="input")["default_samplerate"])
        if rate < 16000:
            rate = 16000
        stream = sd.RawInputStream(
            dtype="int16", samplerate=rate, channels=1, blocksize=rate // 50, callback=callback
        )
        stream.start()
    except Exception:
        raise UserError("无法打开麦克风，请检查默认输入设备和麦克风权限。") from None

    async def packets(first):
        pcm, last = first
        while True:
            yield to_pcm16k(pcm, rate), last
            if last:
                return
            pcm, last = await turns.get()

    async def recognize():
        failures = 0
        while True:
            first = await turns.get()
            if streaming:
                current = packets(first)
                started = time.monotonic()
                try:
                    text = await asr.stream(current)
                    failures = 0
                except ASRError as exc:
                    failures += 1
                    exc.details.update(elapsed_ms=round((time.monotonic() - started) * 1000),
                                       consecutive=failures)
                    if not exc.transient or failures >= MAX_CONSECUTIVE_FAILURES:
                        raise
                    record_asr_error(trace_dir, exc, outcome="skipped")
                    emit("message", "system", f"{exc}本句未执行，仍在聆听，请重说。")
                    text = ""
                if not text:
                    # The socket can finish before the last packet is consumed. Never
                    # let the tail of a discarded utterance start a new command.
                    async for _ in current:
                        pass
                    continue
            else:
                wav = await asyncio.to_thread(to_wav, first[0], rate)
                text = await asr.transcribe(wav)
            if text:
                submit(text, True)

    async def capture():
        detector = Segments()
        i = 0
        while True:
            if overload or turns.full():
                raise UserError("语音处理跟不上输入速度，已停止监听。")
            try:
                chunk = await asyncio.wait_for(queue.get(), 2)
            except TimeoutError:
                raise UserError("麦克风输入已中断。") from None
            packet = detector.feed(chunk, streaming=streaming)
            i += 1
            if i % 3 == 0:
                emit("level", detector.level)
            if packet:
                turns.put_nowait(packet)

    tasks = (asyncio.create_task(recognize()), asyncio.create_task(capture()))
    try:
        emit("voice", True)
        emit("status", "正在聆听", False)
        await asyncio.gather(*tasks)
    finally:
        for task in tasks:
            task.cancel()
        stream.close()
        await asyncio.gather(*tasks, return_exceptions=True)
        emit("level", 0.0)
