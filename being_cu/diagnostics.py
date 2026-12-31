"""Local, bounded per-turn traces. Never serialize prompts, media or raw exceptions."""

from __future__ import annotations

import asyncio
import json
import math
import os
import re
import secrets
import threading
import time
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from pathlib import Path

BUILD_ID = "20261222.2231.effect2"
KEEP_TASKS = 10
_FILE = re.compile(r"(task|asr)-\d{8}T\d{12}Z-[a-f0-9]{12}\.jsonl")
_CURRENT = ContextVar("being_trace", default=None)
_STAMP_LOCK = threading.Lock()
_LAST_STAMP_US = 0


def _next_stamp() -> str:
    """Return a strictly increasing UTC microsecond stamp (avoids ~15ms clock ties on Windows)."""
    global _LAST_STAMP_US
    with _STAMP_LOCK:
        now_us = time.time_ns() // 1000
        if now_us <= _LAST_STAMP_US:
            now_us = _LAST_STAMP_US + 1
        _LAST_STAMP_US = now_us
    sec, usec = divmod(now_us, 1_000_000)
    return datetime.fromtimestamp(sec, timezone.utc).replace(microsecond=usec).strftime("%Y%m%dT%H%M%S%fZ")

# Only locally generated IDs and caller-validated categorical fields may carry strings.
_ENUMS = {
    "mode", "scene", "kind", "source", "stage", "decision", "effect", "outcome",
    "action", "code", "rejection", "exception", "module", "cause", "operation", "intent",
    "event_type", "mode_from", "mode_to", "error_type", "error_source", "code_source", "status_source",
    "game_pressed", "game_released", "game_held_keys", "trigger", "build",
}
_TEXT_FIELDS = {"directive", "reply", "guidance", "hint"}
_PRIVATE = {
    "input", "text", "image", "images", "audio", "goal", "prompt", "data", "password",
    "token", "url", "message", "keys", "key", "reason", "headers", "body", "clipboard",
}
_FAILURES = (
    "执行服务超过 15 秒没有响应", "规划请求超过 10 秒", "未通过最终验收", "已达单次任务动作上限",
    "无法确认操作意图", "未执行桌面操作", "桌面控制未开启", "无法排除 Being 窗口",
    "桌面控制不可用", "系统未授权", "键盘未就绪", "Esc 急停已失去连接", "无法检测 Esc 停止键",
    "连接网关超时", "网关握手失败", "网关证书校验失败", "网关连接失败", "网关已断开",
    "规划未返回有效结果", "还未收到桌面画面", "语音转写服务不可用", "转写失败", "无法打开麦克风",
    "语音处理跟不上输入速度", "麦克风输入已中断", "请在设置中填写豆包语音识别的 API Key",
    "请在设置中填写直连 ASR 接口地址", "转写地址格式无效", "转写地址需使用 WSS 或 HTTPS",
)


def _meta(values):
    for key, value in values.items():
        if key in _PRIVATE:
            continue
        if type(value) in (int, bool) or (type(value) is float and math.isfinite(value)):
            yield key, value
        elif not isinstance(value, str):
            continue
        elif key in ("request_id", "task_id") and re.fullmatch(r"[a-f0-9]{24}", value):
            yield key, value
        elif key in _ENUMS and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", value):
            yield key, value
        elif key in _TEXT_FIELDS and value.strip():
            yield key, " ".join(value.split())[:400]


class _Writer:
    def __init__(self, directory, notify, prefix="task"):
        self.notify = notify
        self.handle = None
        self.start = time.monotonic()
        self.index = 0
        self.warned = False
        try:
            folder = Path(directory)
            folder.mkdir(mode=0o700, parents=True, exist_ok=True)
            if folder.is_symlink():
                raise OSError("unexpected trace directory")
            stamp = _next_stamp()
            path = folder / f"{prefix}-{stamp}-{secrets.token_hex(6)}.jsonl"
            self.handle = open(path, "x", encoding="utf-8", buffering=1,
                               opener=lambda name, flags: os.open(name, flags, 0o600))
            files = sorted(p for p in folder.iterdir() if p != path and p.name.startswith(prefix + "-")
                           and _FILE.fullmatch(p.name)
                           and not p.is_symlink() and p.is_file())
            for old in files[:max(0, len(files) + 1 - KEEP_TASKS)]:
                old.unlink(missing_ok=True)
        except OSError:
            self.warn()

    def warn(self):
        if not self.warned and self.notify:
            self.warned = True
            self.notify("本地任务日志写入异常，请检查磁盘空间和文件夹权限。")

    def write(self, event, fields, *, error_info=None):
        if not self.handle or self.handle.closed:
            return
        self.index += 1
        row = dict(index=self.index, time=datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
                   at_ms=round((time.monotonic() - self.start) * 1000), event=event)
        row.update(_meta(fields))
        if error_info:
            row["error"] = error_info
        try:
            self.handle.write(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n")
        except (OSError, ValueError):
            self.warn()

    def close(self):
        if self.handle:
            try:
                self.handle.close()
            except OSError:
                self.warn()


def trace(event, **metadata):
    writer = _CURRENT.get()
    if writer is not None:
        writer.write(event, metadata)


def trace_error(event, exc, *, writer=None, **metadata):
    """Source location and error class are useful without logging locals or raw server messages."""
    writer = writer or _CURRENT.get()
    if writer is None:
        return
    from .asr import ASRError
    from .config import UserError
    from .wire import GatewayError

    info = {}
    if isinstance(exc, ASRError):
        metadata.update(exc.details)
    elif isinstance(exc, GatewayError):
        # Built from a fixed vocabulary and numeric fields, never the remote message.
        info["description"] = str(exc)
        metadata.update(code=exc.code, code_source=exc.code_source, status=exc.status)
    elif isinstance(exc, UserError):
        # Some UserErrors include page evidence after their category. Do not persist it.
        info["description"] = next((s for s in _FAILURES if str(exc).startswith(s)), "请求未完成")
    elif type(exc) in (ConnectionResetError, ConnectionRefusedError, TimeoutError, PermissionError):
        metadata["errno"] = exc.errno
    frames = []
    tb = exc.__traceback__
    while tb:
        path = Path(tb.tb_frame.f_code.co_filename)
        if path.parent.name == "being_cu":
            metadata.update(module=path.name, line=tb.tb_lineno)
            frames.append(f"{path.name}:{tb.tb_lineno} {tb.tb_frame.f_code.co_name}")
        tb = tb.tb_next
    if frames:
        info["stack"] = frames
    metadata["exception"] = type(exc).__name__
    cause = exc.__cause__ or exc.__context__
    if cause is not None:
        metadata["cause"] = type(cause).__name__
    writer.write(event, metadata, error_info=info)


def record_asr_error(directory, exc, **metadata):
    """Pre-task failures get their own retention budget, even during desktop control."""
    if directory:
        writer = _Writer(directory, None, prefix="asr")
        try:
            trace_error("asr_error", exc, writer=writer, **metadata)
        finally:
            writer.close()


@contextmanager
def task_trace(directory, source, *, notify=None):
    if not directory:
        yield
        return
    writer = _Writer(directory, notify)
    token = _CURRENT.set(writer)
    outcome = "completed"
    try:
        trace("task_start", source=source, build=BUILD_ID)
        yield
    except asyncio.CancelledError:
        outcome = "cancelled"
        raise
    except Exception as exc:
        outcome = "failed"
        trace_error("task_error", exc)
        raise
    finally:
        trace("task_end", outcome=outcome)
        _CURRENT.reset(token)
        writer.close()
