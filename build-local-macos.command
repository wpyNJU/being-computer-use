#!/bin/bash
# Keep macOS privacy grants tied to the same developer certificate and bundle ID.
set -euo pipefail
cd "$(dirname "$0")"
identity="${BEING_SIGN_IDENTITY:-}"
if [ -z "$identity" ]; then
    identity="$(/usr/bin/security find-identity -v -p codesigning |
        /usr/bin/awk '/"Apple Development:/ {print $2}')"
fi
if ! [[ "$identity" =~ ^[0-9A-Fa-f]{40}$ ]]; then
    echo '请在 BEING_SIGN_IDENTITY 中指定一个有效的 Apple Development 证书指纹。'
    exit 1
fi
entitlements="$PWD/macos/entitlements.plist"
if [ ! -f "$entitlements" ]; then
    echo "缺少 macOS 权限配置文件：$entitlements"
    exit 1
fi
mkdir -p build dist
stage="$(mktemp -d "$PWD/build/local-sign.XXXXXX")"
.venv/bin/python -m PyInstaller --noconfirm --distpath "$stage" Being.spec
sign_opts=(--force --sign "$identity" --timestamp=none)
if [ "${BEING_HARDENED_RUNTIME:-0}" = "1" ]; then
    sign_opts+=(--options runtime)
    # Sign nested Mach-O libraries/binaries first before sealing the outer bundle.
    find "$stage/Being.app/Contents" -type f \( -name "*.dylib" -o -name "*.so" \) -print0 |
        while IFS= read -r -d '' bin; do
            /usr/bin/codesign "${sign_opts[@]}" "$bin"
        done
fi
/usr/bin/codesign "${sign_opts[@]}" --entitlements "$entitlements" "$stage/Being.app"
/usr/bin/codesign --verify --deep --strict "$stage/Being.app"
ent_out="$(/usr/bin/codesign -d --entitlements :- "$stage/Being.app" 2>/dev/null || true)"
for required in \
    com.apple.security.cs.allow-unsigned-executable-memory \
    com.apple.security.cs.allow-jit \
    com.apple.security.cs.disable-library-validation \
    com.apple.security.device.audio-input; do
    if ! printf '%s\n' "$ent_out" | grep -q "$required"; then
        echo "签名产物缺少必要 entitlement: $required"
        exit 1
    fi
done
QT_QPA_PLATFORM=offscreen .venv/bin/python -c \
    'import subprocess, sys; subprocess.run([sys.argv[1], "--smoke-test"], check=True, timeout=20)' \
    "$stage/Being.app/Contents/MacOS/Being"
if [ -d dist/Being.app ]; then
    /bin/mv dist/Being.app "$stage/previous.app"
fi
if ! /bin/mv "$stage/Being.app" dist/Being.app; then
    if [ -d "$stage/previous.app" ]; then
        /bin/mv "$stage/previous.app" dist/Being.app
    fi
    exit 1
fi
echo "已更新 $PWD/dist/Being.app"
