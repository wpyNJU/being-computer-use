"""Pluggable UI shell registry.

Each shell module exposes a `run(engine, *, warning="", smoke_test=False) -> int`
entry point that renders a specific form factor (single-line bar, floating orb,
desktop pet, WebView, etc.) driven strictly by `being_cu.engine.Engine`.
"""

from __future__ import annotations

import importlib
from typing import Callable

SHELL_MODULES: dict[str, str] = {
    "bar": "being_cu.shells.bar",
    "orb": "being_cu.shells.orb",
}


def available_shells() -> list[str]:
    return sorted(SHELL_MODULES)


def load_shell(name: str) -> Callable:
    """Import and return the `run` callable for the named shell."""
    key = (name or "bar").strip().lower()
    if key not in SHELL_MODULES:
        raise ValueError(f"未知的 UI 壳：{name}（可选：{', '.join(available_shells())}）")
    module = importlib.import_module(SHELL_MODULES[key])
    return module.run
