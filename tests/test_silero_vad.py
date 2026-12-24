"""Tests for local Silero VAD v5 ONNX integration."""

from __future__ import annotations

import struct
import unittest

from being_cu.vad import SileroVAD, create_vad
from being_cu.voice import Segments


class SileroVADTests(unittest.TestCase):
    def test_silero_vad_loads_and_rejects_silence_and_dc_clicks(self):
        vad = create_vad()
        self.assertIsInstance(vad, SileroVAD)
        silence = bytes(1024)  # 512 int16 zeros (32 ms)
        p_silence = vad.probability(silence)
        self.assertLess(p_silence, 0.1)

        # Constant DC / non-speech pulse should not score as human speech.
        dc = struct.pack("<512h", *([2000] * 512))
        p_dc = vad.probability(dc)
        self.assertLess(p_dc, 0.5)

        vad.reset()
        self.assertEqual(vad.last_prob, 0.0)

    def test_segments_uses_vad_hysteresis_and_resets_after_utterance(self):
        class StubVAD:
            def __init__(self, probs):
                self.probs = iter(probs)
                self.resets = 0

            def probability(self, pcm16k):
                return next(self.probs, 0.0)

            def reset(self):
                self.resets += 1

        # 4 quiet frames -> 6 speech frames (high then mid-prob hysteresis) -> 36 quiet frames
        probs = [0.05] * 4 + [0.85, 0.85, 0.85, 0.40, 0.40, 0.40] + [0.05] * 40
        vad = StubVAD(probs)
        seg = Segments(vad=vad, rate=16000)
        tone = struct.pack("<320h", *([500] * 320))
        silence = bytes(640)
        outputs = []
        for i in range(len(probs)):
            chunk = tone if 4 <= i < 10 else silence
            out = seg.push(chunk)
            if out:
                outputs.append(out)
        self.assertEqual(len(outputs), 1)
        self.assertEqual(vad.resets, 1)


if __name__ == "__main__":
    unittest.main()
