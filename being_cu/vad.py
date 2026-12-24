"""Local neural voice activity detection backed by Silero VAD v5 ONNX."""

from __future__ import annotations

from pathlib import Path

_MODEL_PATH = Path(__file__).resolve().parent / "assets" / "silero_vad.onnx"
_WINDOW = 512
_CONTEXT = 64
_SAMPLE_RATE = 16000


class SileroVAD:
    """Streaming 16 kHz Silero VAD v5 wrapper using ONNX Runtime on CPU."""

    def __init__(self, model_path: Path | str | None = None):
        import numpy as np
        import onnxruntime as ort

        path = Path(model_path) if model_path is not None else _MODEL_PATH
        if not path.is_file():
            raise FileNotFoundError(f"Silero VAD model not found: {path}")
        opts = ort.SessionOptions()
        opts.intra_op_num_threads = 1
        opts.inter_op_num_threads = 1
        self._np = np
        self._session = ort.InferenceSession(str(path), sess_options=opts, providers=["CPUExecutionProvider"])
        self._sr = np.array(_SAMPLE_RATE, dtype=np.int64)
        self.reset()

    def reset(self) -> None:
        np = self._np
        self._state = np.zeros((2, 1, 128), dtype=np.float32)
        self._context = np.zeros((1, _CONTEXT), dtype=np.float32)
        self._buf = np.zeros(0, dtype=np.float32)
        self.last_prob = 0.0

    def probability(self, pcm16k: bytes) -> float:
        """Feed 16 kHz mono int16 PCM and return the latest speech probability in [0, 1]."""
        if not pcm16k:
            return self.last_prob
        np = self._np
        samples = np.frombuffer(pcm16k, dtype="<i2").astype(np.float32) / 32768.0
        if self._buf.size:
            self._buf = np.concatenate((self._buf, samples))
        else:
            self._buf = samples
        probs = []
        offset = 0
        total = self._buf.size
        while offset + _WINDOW <= total:
            window = self._buf[offset : offset + _WINDOW].reshape(1, _WINDOW)
            x = np.concatenate((self._context, window), axis=1)
            out, self._state = self._session.run(
                None,
                {"input": x, "state": self._state, "sr": self._sr},
            )
            self._context = window[:, -_CONTEXT:]
            probs.append(float(out[0][0]))
            offset += _WINDOW
        if offset:
            self._buf = self._buf[offset:]
        if probs:
            self.last_prob = max(probs)
        return self.last_prob


def create_vad() -> SileroVAD | None:
    """Load Silero VAD if ONNX Runtime and the bundled model are available."""
    try:
        return SileroVAD()
    except Exception:
        return None
