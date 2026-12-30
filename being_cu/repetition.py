"""Bounded execution evidence and strategy control. No raw text in diagnostics."""

import asyncio
import io
import re
import time

from PIL import Image, ImageChops, ImageStat

from .desktop import _keys, _number, scroll_step
from .diagnostics import trace


def _mean_abs_diff(a: Image.Image, b: Image.Image) -> float:
    means = ImageStat.Stat(ImageChops.difference(a, b)).mean
    return sum(means) / len(means) if means else 0.0


def images_visually_same(
    before: bytes,
    after: bytes,
    target_xy: tuple[float, float] | None = None,
) -> bool:
    """Compare two JPEG screenshots perceptually (~0.3ms, pure Pillow); falls back to byte equality for non-JPEG buffers."""
    if before == after:
        return True
    if not (
        isinstance(before, bytes)
        and isinstance(after, bytes)
        and before.startswith(b"\xff\xd8")
        and after.startswith(b"\xff\xd8")
    ):
        return False
    try:
        # Pure Pillow (no lazy numpy import): on Windows, importing numpy/OpenBLAS in a
        # background thread while a parent-pipe listener holds a synchronous stdin read
        # deadlocks in libgfortran DllMain (GetFileInformationByHandle vs LdrpLoaderLock).
        with Image.open(io.BytesIO(before)) as raw1, Image.open(io.BytesIO(after)) as raw2:
            im1 = raw1.convert("RGB")
            im2 = raw2.convert("RGB")
        g_diff = _mean_abs_diff(im1.resize((160, 90)), im2.resize((160, 90)))
        if target_xy is not None:
            w, h = im2.size
            if im1.size != im2.size:
                im1 = im1.resize((w, h))
            cx = max(0, min(w - 1, int(round(target_xy[0] / 1000.0 * w))))
            cy = max(0, min(h - 1, int(round(target_xy[1] / 1000.0 * h))))
            rx = max(24, int(round(w * 0.06)))
            ry = max(24, int(round(h * 0.06)))
            box = (max(0, cx - rx), max(0, cy - ry), min(w, cx + rx), min(h, cy + ry))
            if box[2] > box[0] and box[3] > box[1]:
                r_diff = _mean_abs_diff(im1.crop(box), im2.crop(box))
                return r_diff < 2.0 and g_diff < 2.5
        return g_diff < 0.8
    except Exception:
        return False

_CLICKS = ("click", "right_click", "double_click")
_KEYS = ("hotkey", "key_hold", "key_down", "key_up")


def _signature(action):
    """Use the same normalization as the input adapter. Keep no typed content."""
    kind = action.get("action")
    if kind in _CLICKS or kind == "drag":
        fields = ("x", "y", "x2", "y2") if kind == "drag" else ("x", "y")
        return kind, None, tuple(_number(action.get(k), 0, 1000) for k in fields)
    if kind == "scroll":
        dx = scroll_step(action.get("delta_x", 0))
        dy = scroll_step(action.get("delta_y", 0 if dx else -5))
        direction = tuple((n > 0) - (n < 0) for n in (dx, dy))
        return kind, direction, tuple(_number(action.get(k, 500), 0, 1000) for k in ("x", "y"))
    if kind in _KEYS:
        keys = action.get("keys", action.get("key"))
        if kind == "key_up" and (not keys or keys == "all"):
            return None
        return kind, hash(tuple(_keys(keys))), ()
    if kind == "type" and isinstance(action.get("text"), str):
        return kind, hash(action["text"]), ()
    return None


def _same(a, b):
    # Coordinates are normalized to the full display. Compare directly so that
    # targets one unit apart on opposite sides of a grid boundary still match.
    return a[:2] == b[:2] and all(
        abs(x - y) <= limit for x, y, limit in zip(a[2], b[2], (24, 18, 24, 18))
    )


class RepetitionDetector:
    def __init__(self):
        self.recent = []
        self.anchor = None
        self.clicks = self.failures = 0

    def observe(self, action: dict, result: dict, *, mode: str) -> dict | None:
        kind = action.get("action")
        if kind in ("wait", "zoom"):
            return None
        if not result.get("ok"):
            self.recent.clear()
            self.anchor = None
            self.failures += 1
            if self.failures >= 2:
                return dict(reason="failures", count=self.failures)
            return None
        self.failures = 0
        if kind == "move":
            return None
        try:
            # Sustained holds and repeated control inputs are expected during play.
            sig = None if mode == "game" and kind in _KEYS else _signature(action)
        except ValueError:
            sig = None
        if sig is None:
            self.recent.clear()
            self.anchor = None
            return None

        if kind in _CLICKS:
            if self.anchor and _same(self.anchor, sig):
                self.clicks += 1
            else:
                self.anchor, self.clicks = sig, 1
        else:
            self.anchor = None

        self.recent.append(sig)
        del self.recent[:-6]
        # AAAA, ABABAB, ABCABC. Compare each repetition with the first block.
        for period, count in ((1, 4), (2, 6), (3, 6)):
            block = self.recent[-count:]
            if len(block) == count and all(_same(block[i % period], block[i]) for i in range(period, count)):
                return dict(reason="cycle", period=period, count=count)
        if self.anchor and self.clicks >= 2:
            x, y = sig[2]
            return dict(reason="same_area", count=self.clicks, x=round(x), y=round(y))
        return None


_INCIDENTAL = re.compile(
    r'计时|倒数|时钟|时间流逝|动画|光标闪|加载转圈|按键已发送|画面变化|'
    r'\b(timer|clock|countdown|animation|spinner|blink|elapsed time|key sent)\b', re.I,
)


def _target_delta(proof):
    # A changed JPEG plus an affirmative flag is insufficient. Require two
    # distinct states; reject incidental-only signals even on a positive vote.
    before, after = proof.get('before'), proof.get('after')
    if not all(isinstance(v, str) and v.strip() for v in (before, after)):
        return False
    return (before.strip().casefold() != after.strip().casefold()
            and not any(_INCIDENTAL.search(v) for v in (before, after, proof['evidence'])))


class EffectGuard:
    """Task lifetime budget, independent of socket and mode transitions."""

    def __init__(self):
        self.reset(time.monotonic())

    def reset(self, now):
        self.since = now
        self.pending = None
        self.blocked = []
        self.attempts = self.rounds = self.denied = self.stale = 0
        self.idle = self.controls = 0
        self.last_step = 0
        self.loading_since = now
        self.grace = 0

    def end_loading(self, now):
        # A real load deserves time, but toggling wait/continue cannot buy
        # unlimited time. Only a verified change resets the allowance.
        self.grace = min(60, self.grace + max(0, now - self.loading_since))

    @staticmethod
    def signature(action):
        try:
            sig = _signature(action)
        except (TypeError, ValueError):
            return None
        if sig and sig[0] in _CLICKS:
            return ('click', *sig[1:])
        if sig and sig[0] in ('key_down', 'key_hold', 'hotkey'):
            return ('press', *sig[1:])
        return sig

    def rejects(self, action):
        sig = self.signature(action)
        return bool(sig and any(_same(sig, prior) for prior in self.blocked))

    def hold(self, signatures):
        for sig in signatures:
            if sig and not any(_same(sig, prior) for prior in self.blocked):
                self.blocked.append(sig)
        del self.blocked[:-12]

    def ack(self, action, record, before, mode, step, now):
        kind = action['action']
        if kind in ('wait', 'move', 'zoom', 'key_up'):
            self.idle += 1
            return
        self.idle = 0
        self.stale = 0
        self.last_step = step
        control = mode == 'game' and kind in _KEYS
        if control:
            self.controls += 1
        else:
            self.attempts += 1
        self.pending = (record, before, now, self.signature(action))
        trace('effect_pending', step=step, expected=bool(record['expected']), outcome='unknown')

    def snapshot(self):
        if not self.pending:
            return None
        record, before, _, _ = self.pending
        return dict(step=record['step'], expected=record['expected'], paired=bool(before))

    def assess(self, reply, now):
        # Only a locally bound pair from this step, not a model-provided timestamp.
        if not self.pending or reply.get('_checked') != self.last_step or now - self.pending[2] > 15:
            return False
        record, _, _, sig = self.pending
        proof = reply.get('verification')
        if not isinstance(proof, dict) or type(proof.get('step')) is not int or proof['step'] != self.last_step:
            return False
        verdict = proof.get('outcome')
        evidence = proof.get('evidence')
        if not isinstance(evidence, str) or not evidence.strip():
            return False
        if (verdict == 'progress' and record['expected'] and proof.get('expected') == record['expected']
                and proof.get('target_changed') is True and reply.get('_different') is True
                and reply.get('decision') == 'continue' and _target_delta(proof)):
            record['effect'] = 'confirmed_progress'
            trace('effect_verified', step=self.last_step, outcome='progress')
            self.reset(now)
            return True
        if verdict == 'no_progress' and proof.get('expected') == record['expected']:
            record['effect'] = 'no_progress'
            self.hold([sig])
            trace('effect_verified', step=self.last_step, outcome='no_progress')
        return False

    def limit(self, now, waiting):
        if waiting:
            return 'loading' if now - self.loading_since >= 90 or now - self.since >= 150 else None
        if self.denied >= 10:
            return 'correction'
        if self.attempts >= 120 or self.idle >= 120 or self.controls >= 600 or now - self.since >= 240 + self.grace:
            return 'unverified'
        return None


class ProgressMonitor:
    """Match actual executions to the first capture started after their ACK."""

    def __init__(self):
        self.detector = RepetitionDetector()
        self.signatures = []
        self.ready = asyncio.Event()
        self.trigger = None
        self.last_request = -float("inf")
        self.previous = self.pending = None
        self.unchanged = 0

    def _request(self, signal, step, seq):
        now = time.monotonic()
        if self.ready.is_set() or now - self.last_request < 2.5:
            return
        self.last_request = now
        self.trigger = dict(signal, step=step, frame_seq=seq)
        trace("correction_trigger", trigger=signal["reason"], count=signal["count"],
              period=signal.get("period"), step=step, frame_seq=seq)
        self.ready.set()

    def observe(self, action, result, record, *, before, mode, step, seq):
        sig = EffectGuard.signature(action)
        if sig and action.get('action') != 'key_up' and result.get('ok'):
            self.signatures.append(sig)
            del self.signatures[:-6]
        signal = self.detector.observe(action, result, mode=mode)
        if signal:
            self._request(signal, step, seq)
        if action.get("action") in ("move", "wait", "zoom", "key_up"):
            return
        if self.pending is not None:
            # No distinct post-action frame for the previous step.
            self.unchanged = 0
        if mode == "office" and result.get("ok") and before is not None:
            self.pending = (time.monotonic(), before, record, step, seq)
        else:
            self.pending = None
            self.unchanged = 0

    def frame(self, jpeg, started):
        self.previous = jpeg
        if self.pending is None or started < self.pending[0]:
            return
        _, before, record, step, seq = self.pending
        self.pending = None
        target_xy = None
        if record.get("action") in ("click", "double_click", "right_click"):
            rx, ry = record.get("x"), record.get("y")
            if isinstance(rx, (int, float)) and isinstance(ry, (int, float)):
                target_xy = (float(rx), float(ry))
        same = images_visually_same(before, jpeg, target_xy)
        # A changed image could just be animation. Never count it as verified progress.
        if record.get('effect') in ('confirmed_progress', 'no_progress'):
            return
        record["effect"] = "unchanged" if same else "changed_unverified"
        self.unchanged = self.unchanged + 1 if same else 0
        trace("action_observed", step=step, effect=record["effect"])
        if self.unchanged >= 2:
            self._request(dict(reason="unchanged", count=self.unchanged), step, seq)
