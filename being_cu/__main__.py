"""Launch with python -m being_cu or the installed being-computer-use entry point."""

from __future__ import annotations

import argparse
import asyncio
import ctypes
import importlib
import os
import sys
import threading
from typing import Callable

from .config import DEFAULTS
from .engine import Engine, load_engine
from .shells import available_shells, load_shell


def __getattr__(name: str):
    """Lazily expose Bridge for backwards compatibility without importing Qt in --headless mode."""
    if name == "Bridge":
        from .shells.bar import BarBridge

        return BarBridge
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _macos_smoke_preflight() -> None:
    """Exercise libffi closure allocation and PyObjC imports during macOS --smoke-test.

    Under QT_QPA_PLATFORM=offscreen, UI code skips AppKit/Quartz imports. Probing
    ctypes closures and PyObjC explicitly ensures Hardened Runtime builds on Intel
    x86_64 have com.apple.security.cs.allow-unsigned-executable-memory and do not
    hang inside Apple libffi's dlmmap_locked fallback.
    """
    if sys.platform != "darwin":
        return
    probe = ctypes.CFUNCTYPE(ctypes.c_int)(lambda: 42)
    if probe() != 42:
        raise RuntimeError("libffi closure smoke preflight returned unexpected value")
    for mod in ("objc", "AppKit", "Quartz", "HIServices"):
        importlib.import_module(mod)


def _is_pid_alive(pid: int, *, initial_ppid: int | None = None) -> bool:
    """Return False once the watched parent process has exited."""
    if pid <= 0:
        return False
    if os.name != "nt":
        if initial_ppid == pid and os.getppid() != pid:
            return False
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        except OSError:
            return False
    from ctypes import wintypes

    SYNCHRONIZE = 0x00100000
    WAIT_TIMEOUT = 0x00000102
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel32.WaitForSingleObject.restype = wintypes.DWORD
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    handle = kernel32.OpenProcess(SYNCHRONIZE, False, int(pid))
    if not handle:
        return False
    try:
        return kernel32.WaitForSingleObject(handle, 0) == WAIT_TIMEOUT
    finally:
        kernel32.CloseHandle(handle)


class _ParentWatchdog:
    """Terminate cleanly if an external host launcher (e.g. Portal Desktop) exits."""

    def __init__(
        self,
        parent_pid: int,
        on_parent_exit: Callable[[], None],
        *,
        interval: float = 1.0,
        check_alive: Callable[[int], bool] | None = None,
    ):
        self.parent_pid = int(parent_pid)
        self._on_parent_exit = on_parent_exit
        self._interval = max(0.05, float(interval))
        self._initial_ppid = os.getppid() if os.name != "nt" else None
        self._check_alive = check_alive or (lambda pid: _is_pid_alive(pid, initial_ppid=self._initial_ppid))
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self.parent_pid <= 0 or self._thread is not None:
            return
        self._thread = threading.Thread(target=self._run, name="being-parent-watch", daemon=True)
        self._thread.start()

    def _run(self) -> None:
        while not self._stop.wait(self._interval):
            if not self._check_alive(self.parent_pid):
                self._on_parent_exit()
                return

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=1.5)
            self._thread = None


def _default_parent_pid() -> int:
    raw = os.getenv("BEING_PARENT_PID", "").strip()
    if raw.isdigit():
        return int(raw)
    return 0


def _schedule_hard_exit(delay: float = 3.0) -> None:
    timer = threading.Timer(delay, os._exit, args=(0,))
    timer.daemon = True
    timer.start()


def _quit_gui_on_parent_exit() -> None:
    _schedule_hard_exit(3.0)
    qt_widgets = sys.modules.get("PySide6.QtWidgets")
    qt_core = sys.modules.get("PySide6.QtCore")
    if qt_widgets is not None and qt_core is not None:
        app = qt_widgets.QApplication.instance()
        if app is not None:
            qt_core.QMetaObject.invokeMethod(app, "quit", qt_core.Qt.QueuedConnection)
            return
    os._exit(0)


def _parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="being_cu", description="Being Computer Use client")
    parser.add_argument("--smoke-test", action="store_true", help="Launch briefly and exit for build verification.")
    parser.add_argument(
        "--shell",
        default="bar",
        choices=available_shells(),
        help="Local UI shell form factor (default: bar).",
    )
    parser.add_argument("--headless", action="store_true", help="Run core engine without local UI over localhost IPC.")
    parser.add_argument("--ipc-port", type=int, default=8765, help="Loopback WebSocket port in --headless mode.")
    parser.add_argument("--ipc-token", default="", help="Optional bearer/query token for --headless IPC.")
    parser.add_argument(
        "--parent-pid",
        type=int,
        default=_default_parent_pid(),
        help="Optional host launcher PID; exit automatically if the parent process disappears.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(sys.argv[1:] if argv is None else argv)
    if args.headless:
        from .ipc import serve_headless

        engine, _ = load_engine(auto_voice=False)

        async def _run_headless() -> None:
            loop = asyncio.get_running_loop()
            stop_event = asyncio.Event()

            def _on_parent_exit() -> None:
                _schedule_hard_exit(3.0)
                if not loop.is_closed():
                    loop.call_soon_threadsafe(stop_event.set)

            watchdog = _ParentWatchdog(args.parent_pid, _on_parent_exit) if args.parent_pid > 0 else None
            if watchdog is not None:
                watchdog.start()
            try:
                await serve_headless(engine, port=args.ipc_port, token=args.ipc_token or None, stop_event=stop_event)
            finally:
                if watchdog is not None:
                    watchdog.stop()

        asyncio.run(_run_headless())
        return 0

    shell_run = load_shell(args.shell)
    if args.smoke_test:
        _macos_smoke_preflight()
        engine = Engine(None, DEFAULTS.copy(), auto_voice=False)
        return shell_run(engine, smoke_test=True)

    watchdog = _ParentWatchdog(args.parent_pid, _quit_gui_on_parent_exit) if args.parent_pid > 0 else None
    if watchdog is not None:
        watchdog.start()
    try:
        engine, warning = load_engine(auto_voice=True)
        return shell_run(engine, warning=warning, smoke_test=False)
    finally:
        if watchdog is not None:
            watchdog.stop()


if __name__ == "__main__":
    raise SystemExit(main())
