"""One cancellable turn per conversation, separate audio and UI event paths."""

import asyncio
import threading
from collections import deque
from concurrent.futures import ThreadPoolExecutor

from . import voice
from .asr import Transcriber
from .brain import Run, cancel_all, resolve, text
from .config import UserError
from .desktop import Desktop, install_escape
from .wire import Wire, session

STOP = {"停止", "停止操作", "停一下", "暂停操作", "取消任务", "退出语音模式", "退出语音", "退出", "stop"}


class Devices:
    def __init__(self, escape):
        self.desktop = Desktop()
        self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="desktop")
        self.cancelled = threading.Event()
        self.desktop.cancelled = self.cancelled.is_set
        self.listener = None
        self.escape = escape

    async def __call__(self, method, *args):
        if method == "execute" and self.cancelled.is_set():
            raise asyncio.CancelledError
        try:
            return await asyncio.get_running_loop().run_in_executor(
                self.pool, getattr(self.desktop, method), *args
            )
        except Exception:
            raise UserError("桌面控制不可用，请检查录屏、辅助功能和输入权限。") from None

    async def arm(self):
        if self.listener is None or not self.listener.is_alive():
            try:
                self.listener = install_escape(self.escape)
                await asyncio.wait_for(asyncio.to_thread(self.listener.wait), 3)
                if not self.listener.is_alive():
                    raise UserError("Esc 未就绪")
            except Exception:
                raise UserError("无法启动 Esc 急停，请检查系统输入权限。") from None
        if not getattr(self.listener, "IS_TRUSTED", True):
            raise UserError("请在系统设置里为应用开启辅助功能和输入监控后重启。")

    async def watch(self):
        while True:
            if self.listener is not None and not self.listener.is_alive():
                raise UserError("Esc 急停已失去连接。")
            await self("release" if self.desktop.focused else "tick")
            await asyncio.sleep(1 / 60)

    async def close(self):
        if self.listener:
            self.listener.stop()
        await self("close")
        self.pool.shutdown(wait=True, cancel_futures=True)


class Conversation:
    def __init__(self, wire, device, emit):
        self.wire = wire
        self.device = device
        self.emit = emit
        self.history = deque(maxlen=12)
        self.turn = self.mic = None
        self.generation = 0
        self.audio_epoch = 0
        self.lock = asyncio.Lock()
        self.audio_lock = asyncio.Lock()

    def _idle(self):
        if not self.turn or self.turn.done() or self.turn is asyncio.current_task():
            self.emit("status", "正在聆听" if self.mic and not self.mic.done() else "就绪", False)

    def _reply(self, reply):
        self.history.append({"role": "assistant", "text": reply})
        self.emit("message", "assistant", reply)

    def submit(self, message, spoken=False):
        utterance = message.strip()
        if not utterance:
            return
        self.emit("message", "user", utterance)
        if utterance.lower().strip("，。！.! ") in STOP:
            self.stop()
            return
        self.generation += 1
        self.device.cancelled.set()
        if self.turn and not self.turn.done():
            self.turn.cancel()
        self.turn = asyncio.create_task(self._turn(utterance, spoken, self.generation))

    async def _turn(self, utterance, spoken, generation):
        async with self.lock:
            if generation != self.generation:
                return
            self.device.cancelled.clear()
            self.emit("status", "理解中", True)
            try:
                if len(utterance) > 4000:
                    raise UserError("这条指令超过 4000 个字符，请分段输入。")
                self.wire.endpoint()
                enabled = self.wire.config["control_enabled"]
                prior = list(self.history)
                self.history.append({"role": "user", "text": utterance})
                # Let Qt complete the non-activating handoff before the first screen sample.
                if enabled:
                    await self.device.arm()
                    await asyncio.sleep(0.16)
                async with self.wire.connect() as link:
                    intent = await resolve(
                        link, self.device, prior, "voice" if spoken else "text", utterance, enabled
                    )
                    kind = intent.get("intent")
                    reply = text(intent, "reply", 4800)
                    if kind in ("chat", "clarify", "stop"):
                        self._reply(reply or ("已停止。" if kind == "stop" else "请补充一下你的目标。"))
                        return
                    if kind != "task":
                        raise UserError("无法确认操作意图，没有执行任何动作。")
                    if not enabled:
                        raise UserError(
                            "桌面控制未开启。请在设置中允许查看屏幕和控制鼠标键盘，再发送指令。"
                        )
                    if reply:
                        self._reply(reply)
                    runner = Run(link, self.device, self.emit, utterance, intent)
                    work = asyncio.create_task(runner.execute())
                    watchdog = asyncio.create_task(self.device.watch())
                    try:
                        done, _ = await asyncio.wait({work, watchdog}, return_when=asyncio.FIRST_COMPLETED)
                        if watchdog in done:
                            watchdog.result()
                        self._reply(work.result())
                    finally:
                        await cancel_all(work, watchdog)
            except UserError as exc:
                self.emit("message", "system", str(exc))
            except Exception as exc:
                self.emit(
                    "message", "system", f"当前请求已中止，请检查网关和权限（{type(exc).__name__}）。"
                )
            finally:
                try:
                    await self.device("release")
                finally:
                    if generation == self.generation:
                        self._idle()

    def set_voice(self, active):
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
                await voice.listen(Transcriber(self.wire.http, self.wire.config), audio_event, recognized)
            except UserError as exc:
                self.emit("message", "system", str(exc))
            except Exception:
                self.emit("message", "system", "语音连接中断，请检查麦克风和转写服务。")
            finally:
                if epoch == self.audio_epoch:
                    self.mic = None
                    self.emit("voice", False)
                    self._idle()

    def stop(self):
        self.generation += 1
        self.device.cancelled.set()
        if self.turn and not self.turn.done():
            self.turn.cancel()
        self.set_voice(False)
        self.emit("status", "已停止", False)

    async def close(self):
        turn, mic = self.turn, self.mic
        self.stop()
        await asyncio.gather(*(t for t in (turn, mic) if t), return_exceptions=True)
        await self.device.close()


class Runtime(threading.Thread):
    """Asyncio owns sockets. Only signals cross back to the GUI thread."""

    def __init__(self, settings, emit):
        super().__init__(name="being-wss", daemon=True)
        self.settings, self.emit = settings, emit
        self.chat = None
        self.device = Devices(self.stop_now)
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
            self.emit("status", "设置已保存", False)
        elif command == "stop":
            self.chat.stop()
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
            self.chat = Conversation(Wire(http, self.settings), self.device, self.emit)
            await self.finished.wait()
            await self.chat.close()

    def run(self):
        asyncio.set_event_loop(self.loop)
        try:
            self.loop.run_until_complete(self._serve())
        finally:
            self.loop.run_until_complete(self.loop.shutdown_asyncgens())
            self.loop.close()
