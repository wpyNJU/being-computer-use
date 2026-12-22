"""Push short utterances over WSS. No audio is stored on disk."""

import asyncio
import io
import math
import struct
import wave
from collections import deque

from .config import UserError


def to_wav(pcm, rate):
    # Average each source interval for common 44.1/48 kHz input devices.
    if rate != 16000:
        samples = memoryview(pcm).cast("h")
        output = bytearray(2 * (len(samples) * 16000 // rate))
        start = 0
        for i in range(len(output) // 2):
            end = (i + 1) * rate // 16000
            struct.pack_into("<h", output, 2 * i, sum(samples[start:end]) // (end - start))
            start = end
        pcm = output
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
        self.level = 0.0

    def push(self, chunk):
        samples = memoryview(chunk).cast("h")
        rms = math.sqrt(sum(x * x for x in samples) / max(1, len(samples)))
        self.level = min(1.0, rms / 3600)
        speech = rms > max(160, self.noise * 2.7)
        if not self.parts:
            self.pre.append(chunk)
            if not speech:
                self.noise = min(480, 0.97 * self.noise + 0.03 * rms)
                self.loud = 0
                return
            self.loud += 1
            if self.loud < 3:
                return
            self.parts = list(self.pre)
            self.pre.clear()
            return
        self.parts.append(chunk)
        self.silent = 0 if speech else self.silent + 1
        self.loud += int(speech)
        if self.silent >= 23 or len(self.parts) >= 1000:
            out = b"".join(self.parts) if self.loud >= 7 else None
            self.loud = self.silent = 0
            self.parts.clear()
            return out


async def listen(asr, emit, submit):
    import sounddevice as sd

    asr.check()
    loop = asyncio.get_running_loop()
    queue = asyncio.Queue(maxsize=200)
    turns = asyncio.Queue(maxsize=3)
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

    async def recognize():
        while True:
            wav = await asyncio.to_thread(to_wav, await turns.get(), rate)
            text = await asr.transcribe(wav)
            if text:
                submit(text, True)

    detector = Segments()
    task = asyncio.create_task(recognize())
    try:
        emit("voice", True)
        emit("status", "正在聆听", False)
        i = 0
        while True:
            if task.done():
                await task
            if overload or turns.full():
                raise UserError("语音处理跟不上输入速度，已停止监听。")
            try:
                chunk = await asyncio.wait_for(queue.get(), 2)
            except TimeoutError:
                raise UserError("麦克风输入已中断。") from None
            pcm = detector.push(chunk)
            i += 1
            if i % 3 == 0:
                emit("level", detector.level)
            if pcm:
                turns.put_nowait(pcm)
    finally:
        task.cancel()
        stream.close()
        await asyncio.gather(task, return_exceptions=True)
        emit("level", 0.0)
