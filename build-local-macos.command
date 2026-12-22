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
mkdir -p build dist
stage="$(mktemp -d "$PWD/build/local-sign.XXXXXX")"
.venv/bin/python -m PyInstaller --noconfirm --distpath "$stage" Being.spec
/usr/bin/codesign --force --sign "$identity" --timestamp=none "$stage/Being.app"
/usr/bin/codesign --verify --deep --strict "$stage/Being.app"
QT_QPA_PLATFORM=offscreen "$stage/Being.app/Contents/MacOS/Being" --smoke-test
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
