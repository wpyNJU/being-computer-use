# Build with python -m PyInstaller --noconfirm Being.spec
import sys
from PyInstaller.utils.hooks import collect_submodules, copy_metadata

mac = sys.platform == "darwin"
platform_id = "darwin" if mac else "win32"
hidden = [f"pynput.{component}._{platform_id}" for component in ("mouse", "keyboard")]
hidden += [f"pynput._util.{platform_id}", "keyring.backends.macOS" if mac else "keyring.backends.Windows",
           "mss." + ("darwin" if mac else "windows")]
hidden += collect_submodules("jaraco") + collect_submodules("being_cu.shells") + ["being_cu.ipc"]
datas = copy_metadata("keyring") + [("being_cu/assets/silero_vad.onnx", "being_cu/assets")]
a = Analysis(["launcher.py"], hiddenimports=hidden, datas=datas,
             excludes=["PySide6.QtWebEngineCore", "PySide6.QtQml", "PySide6.QtQuick"])
pyz = PYZ(a.pure)
exe = EXE(pyz, a.scripts, [], exclude_binaries=True, name="Being",
          console=False, debug=False, upx=False, icon="docs/being.png",
          entitlements_file="macos/entitlements.plist" if mac else None)
dist = COLLECT(exe, a.binaries, a.datas, upx=False, name="Being")
if mac:
    app = BUNDLE(dist, name="Being.app", icon="docs/being.png",
                 bundle_identifier="com.wpynju.beingcomputeruse",
                 info_plist={"NSMicrophoneUsageDescription":"语音输入时采集语音并发送至你配置的转写服务。",
                             "NSHighResolutionCapable":True, "LSUIElement":True})
