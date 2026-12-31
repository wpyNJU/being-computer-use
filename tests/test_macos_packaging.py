"""Regression tests for macOS Hardened Runtime entitlements, smoke preflight, and parent watchdog."""

from __future__ import annotations

import os
import plistlib
import threading
import unittest
from pathlib import Path
from unittest import mock

from being_cu import __main__ as cli

ROOT = Path(__file__).resolve().parent.parent
REQUIRED_MACOS_ENTITLEMENTS = (
    "com.apple.security.cs.allow-unsigned-executable-memory",
    "com.apple.security.cs.allow-jit",
    "com.apple.security.cs.disable-library-validation",
    "com.apple.security.device.audio-input",
)


class MacOSPackagingTests(unittest.TestCase):
    def test_entitlements_plist_contains_required_hardened_runtime_keys(self):
        plist_path = ROOT / "macos" / "entitlements.plist"
        self.assertTrue(plist_path.is_file(), "macos/entitlements.plist must exist")
        data = plistlib.loads(plist_path.read_bytes())
        for key in REQUIRED_MACOS_ENTITLEMENTS:
            self.assertIs(data.get(key), True, f"Missing or false entitlement: {key}")

    def test_pyinstaller_spec_embeds_macos_entitlements(self):
        spec_text = (ROOT / "Being.spec").read_text(encoding="utf-8")
        self.assertIn('entitlements_file="macos/entitlements.plist" if mac else None', spec_text)

    def test_local_macos_build_script_signs_and_verifies_entitlements(self):
        script_bytes = (ROOT / "build-local-macos.command").read_bytes()
        self.assertNotIn(b"\r\n", script_bytes, "macOS .command script must use LF line endings")
        script_text = script_bytes.decode("utf-8")
        self.assertIn("macos/entitlements.plist", script_text)
        self.assertIn("--entitlements", script_text)
        self.assertIn("com.apple.security.cs.allow-unsigned-executable-memory", script_text)
        self.assertIn("timeout=20", script_text)

    def test_ci_workflow_covers_intel_macos_and_hardened_runtime(self):
        wf = (ROOT / ".github" / "workflows" / "desktop.yml").read_text(encoding="utf-8")
        self.assertIn("macos-15-intel", wf)
        self.assertIn("macos/entitlements.plist", wf)
        self.assertIn("--options runtime", wf)
        self.assertIn("com.apple.security.cs.allow-unsigned-executable-memory", wf)


class SmokePreflightAndWatchdogTests(unittest.TestCase):
    def test_macos_smoke_preflight_exercises_libffi_and_pyobjc_on_darwin(self):
        imported = []

        def fake_import(name):
            imported.append(name)
            return object()

        with mock.patch.object(cli.sys, "platform", "darwin"), mock.patch.object(
            cli.importlib, "import_module", side_effect=fake_import
        ):
            cli._macos_smoke_preflight()

        self.assertEqual(imported, ["objc", "AppKit", "Quartz", "HIServices"])

    def test_macos_smoke_preflight_is_noop_on_non_darwin(self):
        with mock.patch.object(cli.sys, "platform", "win32"), mock.patch.object(
            cli.importlib, "import_module"
        ) as mocked:
            cli._macos_smoke_preflight()
        mocked.assert_not_called()

    def test_parse_args_parent_pid_flag_and_env(self):
        with mock.patch.dict(os.environ, {"BEING_PARENT_PID": "4321"}, clear=False):
            args_env = cli._parse_args([])
            self.assertEqual(args_env.parent_pid, 4321)
            args_flag = cli._parse_args(["--parent-pid", "9876"])
            self.assertEqual(args_flag.parent_pid, 9876)

    def test_parent_watchdog_triggers_once_when_parent_dies(self):
        calls = 0
        triggered = threading.Event()
        alive_states = iter([True, True, False])

        def check_alive(_pid):
            return next(alive_states, False)

        def on_exit():
            nonlocal calls
            calls += 1
            triggered.set()

        wd = cli._ParentWatchdog(12345, on_exit, interval=0.05, check_alive=check_alive)
        wd.start()
        try:
            self.assertTrue(triggered.wait(1.0), "watchdog should fire once parent disappears")
            self.assertEqual(calls, 1)
        finally:
            wd.stop()

    def test_parent_watchdog_does_not_fire_while_parent_alive(self):
        triggered = threading.Event()
        wd = cli._ParentWatchdog(os.getpid(), triggered.set, interval=0.05, check_alive=lambda _pid: True)
        wd.start()
        try:
            self.assertFalse(triggered.wait(0.18))
        finally:
            wd.stop()

    def test_is_pid_alive_detects_current_process(self):
        self.assertTrue(cli._is_pid_alive(os.getpid()))
        self.assertFalse(cli._is_pid_alive(0))


if __name__ == "__main__":
    unittest.main()
