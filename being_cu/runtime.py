"""One cancellable turn per conversation, separate audio and UI event paths."""

import asyncio
import io
import platform
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress

from PIL import Image

from . import voice
from .asr import ASRError, Transcriber
from .brain import HumanHandoff, Run, cancel_all, resolve, text
from .config import UserError
from .desktop import Desktop, FULL_WIDTH, JPEG_QUALITY, KEYBOARD_INPUT, install_escape
from .diagnostics import record_asr_error, task_trace, trace, trace_error
from .wire import Wire, session

EXIT_VOICE = {"退出语音模式", "退出语音"}
STOP = {"停止", "停止操作", "停一下", "暂停操作", "取消任务", "退出", "stop"} | EXIT_VOICE


def _mac_control_name():
    version = platform.mac_ver()[0].split(".")[0]
    return "系统与 App 保护覆盖" if version.isdigit() and int(version) >= 27 else "辅助功能"


def validate_desktop_access():
    """Read actual grants for this build, without capturing input or prompting."""
    if platform.system() != "Darwin":
        return
    from HIServices import AXIsProcessTrusted
    from Quartz import CGPreflightScreenCaptureAccess, CGPreflightListenEventAccess

    missing = []
    if not AXIsProcessTrusted():
        missing.append(_mac_control_name())
    if not CGPreflightListenEventAccess():
        missing.append("输入监控")
    if not CGPreflightScreenCaptureAccess():
        missing.append("录屏与系统录音")
    if missing:
        raise UserError("系统未授权当前版本的 Being 使用" + "、".join(missing) + "。请检查「隐私与安全」并重启 Being。")


class Devices:
    def __init__(self, escape, emit=None):
        self.desktop = Desktop()
        self.emit = emit
        self.capture_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="screen")
        self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="desktop")
        self.cancelled = threading.Event()
        self.desktop.cancelled = self.cancelled.is_set
        self.listener = None
        self.escape = escape
        self.input_ready = False

    def prepare_input(self):
        """Called by the GUI thread both at launch and after enabling control."""
        try:
            self.desktop.prepare_input()
        except Exception as exc:
            self.input_ready = False
            raise UserError("键盘初始化失败，请检查输入法和输入权限后重新保存设置。") from exc
        self.input_ready = True

    async def __call__(self, method, *args):
        if method == "execute" and self.cancelled.is_set():
            raise asyncio.CancelledError
        started = time.monotonic()
        if (method == "execute" and self.emit and self.desktop.owns_keyboard and not self.desktop.focused
                and args[0].get("action") in KEYBOARD_INPUT):
            trace("keyboard_handoff")
            self.emit("handoff")
            # Let the GUI relinquish focus before injecting anything, including paste.
            for _ in range(16):
                if self.cancelled.is_set():
                    raise asyncio.CancelledError
                if not self.desktop.owns_keyboard or self.desktop.focused:
                    break
                await asyncio.sleep(0.02)
        try:
            result = await asyncio.get_running_loop().run_in_executor(
                self.capture_pool if method in ('capture', 'close_screen') else self.pool,
                getattr(self.desktop, method), *args
            )
        except Exception as exc:
            trace_error("device_error", exc, operation=method, elapsed_ms=round((time.monotonic() - started) * 1000))
            if method == "capture" and self.desktop.filtered_capture is not None:
                raise UserError("无法排除 Being 窗口，已停止采集画面。") from None
            raise UserError("桌面控制不可用，请检查录屏、辅助功能和输入权限。") from None
        if method == "capture":
            # Read only the JPEG header, without decoding or saving the pixels.
            dimensions = {}
            with suppress(OSError), Image.open(io.BytesIO(result[0]), formats=["JPEG"]) as image:
                dimensions = dict(jpeg_width=image.width, jpeg_height=image.height)
            req_width, quality = self.desktop.resolve_capture(args[0] if args else FULL_WIDTH)
            trace("capture", width=result[1], height=result[2], max_width=req_width,
                  jpeg_quality=quality, **dimensions,
                  cropped=len(args) > 1 and args[1] is not None, jpeg_bytes=len(result[0]),
                  elapsed_ms=round((time.monotonic() - started) * 1000))
        if method == "execute" and self.emit and result.get("error") == "overlay_blocked":
            self.emit("avoid", *self.desktop.blocked_point)
        return result

    async def arm(self):
        if not self.input_ready:
            raise UserError("键盘未就绪，已暂停桌面控制。请检查输入法和输入权限后重新保存设置。")
        validate_desktop_access()
        if self.listener is None or not self.listener.is_alive():
            try:
                self.listener = install_escape(self.escape)
                await asyncio.wait_for(asyncio.to_thread(self.listener.wait), 3)
            except Exception as exc:
                self.disarm()
                raise UserError(f"启动停止键检测失败（{type(exc).__name__}），已暂停控制。") from None
        if not getattr(self.listener, "IS_TRUSTED", True):
            raise UserError("系统未授权输入监控，请检查「隐私与安全」。")
        if getattr(self.listener, "failure", None) or not self.listener.is_alive():
            raise UserError("无法检测 Esc 停止键，已暂停控制。")

    def disarm(self):
        if self.listener is not None:
            self.listener.stop()
            self.listener = None

    async def watch(self):
        while True:
            if self.listener is not None and not self.listener.is_alive():
                raise UserError("Esc 急停已失去连接。")
            await self("release" if self.desktop.focused or self.desktop.owns_keyboard else "tick")
            await asyncio.sleep(1 / 60)

    async def close(self):
        self.disarm()
        try:
            await self("close")
            await self("close_screen")
        finally:
            for pool in (self.pool, self.capture_pool):
                pool.shutdown(wait=False, cancel_futures=True)


class Conversation:
    def __init__(self, wire, device, emit, trace_dir=None):
        self.trace_dir = trace_dir
        self.wire = wire
        self.device = device
        self.emit = emit
        self.history = deque(maxlen=12)
        self.turn = self.mic = None
        self.generation = 0
        self.audio_epoch = 0
        self.intervention_id = 0
        self.pending_human = None
        self.reconnecting = False
        self.release_task = None
        self.lock = asyncio.Lock()
        self.audio_lock = asyncio.Lock()

    def _idle(self):
        if not self.turn or self.turn.done() or self.turn is asyncio.current_task():
            self.emit("status", "正在聆听" if self.mic and not self.mic.done() else "就绪", False)

    def _reply(self, reply, role="assistant"):
        self.history.append({"role": "assistant", "text": reply})
        self.emit("message", role, reply)

    def _asr_context(self):
        return [item["text"] for item in reversed(self.history) if item.get("text")]

    def submit(self, message, spoken=False):
        utterance = message.strip()
        if not utterance:
            return
        cleaned = utterance.lower().strip("，。！.! ")
        stopping = cleaned in STOP
        if self.pending_human is not None and not stopping:
            return
        self.emit("message", "user", utterance)
        if stopping:
            self.stop(keep_voice=spoken and cleaned not in EXIT_VOICE)
            return
        self.generation += 1
        self.device.cancelled.set()
        if self.turn and not self.turn.done():
            self.turn.cancel()
        self.turn = asyncio.create_task(self._turn(utterance, spoken, self.generation))

    async def wait_for_human(self, reason):
        """The stream is stopped. Keep Escape armed, with no mic or inference running."""
        await self.device("release")
        was_listening = self.mic is not None and not self.mic.done()
        if was_listening:
            self.set_voice(False)
        self.intervention_id += 1
        self.pending_human = asyncio.get_running_loop().create_future()
        trace("manual_pause", pause_id=self.intervention_id)
        self.emit("intervention", self.intervention_id, reason)
        try:
            await self.pending_human
        finally:
            self.pending_human = None
        if self.device.cancelled.is_set():
            raise asyncio.CancelledError
        self.reconnecting = True
        generation, epoch = self.generation, self.audio_epoch

        def settled(connected):
            if generation != self.generation or self.device.cancelled.is_set():
                return
            self.reconnecting = False
            if not connected:
                trace("manual_reconnect_failed", pause_id=self.intervention_id)
                return
            trace("manual_resume", pause_id=self.intervention_id)
            self.emit("resume")
            if was_listening and epoch == self.audio_epoch:
                self.set_voice(True)

        return settled

    def handled(self, request_id):
        if (request_id == self.intervention_id and self.pending_human is not None
                and not self.pending_human.done() and not self.device.cancelled.is_set()):
            self.pending_human.set_result(None)

    async def _turn(self, utterance, spoken, generation):
        async with self.lock:
            if generation != self.generation:
                return
            self.device.cancelled.clear()
            self.emit("status", "理解中", True)
            try:
                with task_trace(self.trace_dir, "voice" if spoken else "text",
                                notify=lambda msg: self.emit("message", "system", msg)):
                    try:
                        await self._request(utterance, spoken)
                    finally:
                        try:
                            await self.device("release")
                            trace("keys_released")
                        finally:
                            self.device.disarm()
            except UserError as exc:
                self.emit("message", "system", str(exc))
            except Exception as exc:
                self.emit(
                    "message", "system", f"当前请求已中止，请检查网关和权限（{type(exc).__name__}）。"
                )
            finally:
                if generation == self.generation:
                    self._idle()

    async def _request(self, utterance, spoken):
        if len(utterance) > 4000:
            raise UserError("这条指令超过 4000 个字符，请分段输入。")
        self.wire.endpoint()
        enabled = self.wire.config["control_enabled"]
        trace("desktop_control", enabled=enabled)
        control_issue = ""
        prior = list(self.history)
        self.history.append({"role": "user", "text": utterance})
        # Let Qt complete the non-activating handoff before the first screen sample.
        if enabled:
            try:
                await self.device.arm()
                trace("escape_armed")
                await asyncio.sleep(0.16)
            except UserError as exc:
                trace_error("device_unavailable", exc)
                # Retain chat but never capture or act without a working emergency stop.
                control_issue = str(exc)
                enabled = False
                self.emit("status", "仅文字 · 理解中", True)
        async with self.wire.connect() as link:
            intent = await resolve(
                link, self.device, prior, "voice" if spoken else "text", utterance, enabled
            )
            kind = intent.get("intent")
            trace("intent", kind=kind if kind in ("chat", "clarify", "task", "stop") else "unknown")
            reply = text(intent, "reply", 4800)
            if kind in ("chat", "clarify", "stop"):
                self._reply(reply or ("已停止。" if kind == "stop" else "请补充一下你的目标。"))
                return
            if kind != "task":
                raise UserError("无法确认操作意图，没有执行任何动作。")
            if not enabled:
                if control_issue:
                    raise UserError("未执行桌面操作。" + control_issue)
                raise UserError(
                    "桌面控制未开启。请在设置中允许查看屏幕和控制鼠标键盘，再发送指令。"
                )
            if reply:
                self._reply(reply)
            runner = Run(link, self.device, self.emit, utterance, intent)
            runner.reconnect = self.wire.connect
            self.emit("takeover", runner.goal)
            work = asyncio.create_task(runner.execute())
            watchdog = asyncio.create_task(self.device.watch())
            try:
                done, _ = await asyncio.wait({work, watchdog}, return_when=asyncio.FIRST_COMPLETED)
                if watchdog in done:
                    watchdog.result()
                self._reply(work.result(), role="summary")
                trace("verified", steps=runner.steps, frames=runner.seq)
            except HumanHandoff as exc:
                self._reply(str(exc), role="human")
                trace("need_human_notice", steps=runner.steps, frames=runner.seq)
            finally:
                try:
                    await cancel_all(work, watchdog)
                finally:
                    self.emit("takeover_end")

    def set_voice(self, active):
        if active and (self.pending_human is not None or self.reconnecting):
            return
        self.audio_epoch += 1
        if self.mic and not self.mic.done():
            self.mic.cancel()
        if active:
            self.mic = asyncio.create_task(self._listen(self.audio_epoch))
        else:
            self.mic = None
            self.emit("voice", False)
            self._idle()

    async def _listen(self, epoch):
        async with self.audio_lock:
            if epoch != self.audio_epoch:
                return

            def recognized(value, spoken):
                if epoch == self.audio_epoch:
                    self.submit(value, spoken)

            def audio_event(event, *args):
                if epoch != self.audio_epoch:
                    return
                if event == "status" and self.turn and not self.turn.done():
                    return
                self.emit(event, *args)

            try:
                self.wire.endpoint()
                await voice.listen(
                    Transcriber(self.wire.http, self.wire.config, context=self._asr_context),
                    audio_event,
                    recognized,
                    trace_dir=self.trace_dir,
                )
            except Exception as exc:
                record_asr_error(self.trace_dir, exc, stage="listener", outcome="stopped")
                message = str(exc) if isinstance(exc, UserError) else "语音连接中断，请检查麦克风和转写服务。"
                if isinstance(exc, ASRError) and exc.transient and "consecutive" in exc.details:
                    message += f"连续 {exc.details['consecutive']} 句转写失败，已停止监听。"
                audio_event("message", "system", message)
            finally:
                if epoch == self.audio_epoch:
                    self.mic = None
                    self.emit("voice", False)
                    self._idle()

    def stop(self, *, keep_voice=False):
        was_running = bool((self.turn and not self.turn.done()) or self.pending_human is not None)
        self.generation += 1
        self.device.cancelled.set()
        if self.turn and not self.turn.done():
            self.turn.cancel()
        if was_running:
            marker = "用户已手动停止并取消上一个任务；除非用户明确要求继续旧任务，否则后续输入一律按全新独立任务处理。"
            if not self.history or self.history[-1].get("text") != marker:
                self.history.append({"role": "system", "text": marker})
        if not keep_voice:
            self.set_voice(False)
        self.reconnecting = False
        self.release_task = asyncio.create_task(self._confirm_stop(self.generation))

    async def _confirm_stop(self, generation):
        try:
            await self.device("release")
        except Exception:
            status = "未能确认松键，请检查键盘"
        else:
            status = "正在聆听" if self.mic and not self.mic.done() else "已停止"
        if generation == self.generation:
            self.emit("status", status, False)

    async def close(self):
        turn, mic = self.turn, self.mic
        self.stop()
        await asyncio.gather(*(t for t in (turn, mic) if t), return_exceptions=True)
        await self.release_task
        await self.device.close()


class Runtime(threading.Thread):
    """Asyncio owns sockets. Only signals cross back to the GUI thread."""

    def __init__(self, settings, emit, trace_dir=None):
        super().__init__(name="being-wss", daemon=True)
        self.trace_dir = trace_dir
        self.settings, self.emit = settings, emit
        self.chat = None
        self.device = Devices(self.stop_now, emit)
        self.device.desktop.resolution = settings.get("resolution", "high")
        self.loop = asyncio.new_event_loop()

    def send(self, command, *args):
        if not self.loop.is_closed():
            self.loop.call_soon_threadsafe(self._dispatch, command, *args)

    def _dispatch(self, command, *args):
        if self.chat is None:
            self.loop.call_soon(self._dispatch, command, *args)
            return
        if command == "quit":
            self.finished.set()
        elif command == "settings":
            self.chat.stop()
            self.chat.history.clear()
            self.chat.wire.config = args[0]
            self.device.desktop.resolution = args[0].get("resolution", "high")
            self.emit("status", "设置已保存", False)
        elif command == "stop":
            self.chat.stop(keep_voice=True)
        elif command == "handled":
            self.chat.handled(*args)
        elif command == "voice":
            self.chat.set_voice(*args)
        elif command == "submit":
            self.chat.submit(*args)

    def stop_now(self):
        self.device.cancelled.set()
        self.send("stop")

    async def _serve(self):
        async with session() as http:
            self.finished = asyncio.Event()
            self.chat = Conversation(Wire(http, self.settings), self.device, self.emit, self.trace_dir)
            await self.finished.wait()
            await self.chat.close()

    def run(self):
        asyncio.set_event_loop(self.loop)
        try:
            self.loop.run_until_complete(self._serve())
        finally:
            self.loop.run_until_complete(self.loop.shutdown_asyncgens())
            self.loop.close()
