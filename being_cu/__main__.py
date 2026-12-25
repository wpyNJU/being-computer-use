"""Launch with python -m being_cu or the installed being-computer-use entry point."""

from __future__ import annotations

import argparse
import asyncio
import sys

from .config import DEFAULTS
from .engine import Engine, load_engine
from .shells import available_shells, load_shell


def __getattr__(name: str):
    """Lazily expose Bridge for backwards compatibility without importing Qt in --headless mode."""
    if name == "Bridge":
        from .shells.bar import BarBridge

        return BarBridge
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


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
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(sys.argv[1:] if argv is None else argv)
    if args.headless:
        from .ipc import serve_headless

        engine, _ = load_engine(auto_voice=False)
        asyncio.run(serve_headless(engine, port=args.ipc_port, token=args.ipc_token or None))
        return 0

    shell_run = load_shell(args.shell)
    if args.smoke_test:
        engine = Engine(None, DEFAULTS.copy(), auto_voice=False)
        return shell_run(engine, smoke_test=True)

    engine, warning = load_engine(auto_voice=True)
    return shell_run(engine, warning=warning, smoke_test=False)


if __name__ == "__main__":
    raise SystemExit(main())
