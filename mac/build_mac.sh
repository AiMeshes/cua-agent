#!/bin/bash
# Build the macOS CUA desktop client .app and DMG.
set -euo pipefail
cd "$(dirname "$0")"

APP_NAME="agent客户端"
DMG_NAME="agent客户端-mac-arm64.dmg"
PY="${PYTHON:-python3}"

[ -f app.icns ] || "$PY" make_icon.py

rm -rf build dist "${APP_NAME}.spec"

"$PY" -m PyInstaller \
  --noconfirm --clean --windowed \
  --name "$APP_NAME" \
  --osx-bundle-identifier "com.cua.agent.client" \
  --icon app.icns \
  --paths . \
  --exclude-module torch \
  --exclude-module torchvision \
  --exclude-module torchaudio \
  --exclude-module transformers \
  --exclude-module matplotlib \
  --exclude-module numpy \
  --exclude-module pandas \
  --exclude-module scipy \
  --exclude-module numba \
  --exclude-module llvmlite \
  --exclude-module pyarrow \
  --exclude-module fsspec \
  --exclude-module numexpr \
  --exclude-module pytest \
  --exclude-module trio \
  --exclude-module aiohttp \
  --exclude-module IPython \
  --exclude-module jupyter \
  --exclude-module notebook \
  window_entry.py

APP="dist/${APP_NAME}.app"
[ -d "$APP" ] || { echo "app bundle missing: $APP" >&2; exit 1; }

# Ship a default config.json inside Resources so the app works out of the box.
if [ -f config.json ]; then
  cp config.json "$APP/Contents/Resources/config.json"
  chmod 600 "$APP/Contents/Resources/config.json"
fi

# Ad-hoc re-sign after adding resources.
codesign --force --deep --sign - "$APP" >/dev/null

# Stage DMG contents: app + Applications symlink.
STAGE="build/dmg"
rm -rf "$STAGE"
mkdir -p "$STAGE"
cp -R "$APP" "$STAGE/"
ln -s /Applications "$STAGE/Applications"

rm -f "dist/${DMG_NAME}"
hdiutil create -volname "$APP_NAME" -srcfolder "$STAGE" -ov -format UDZO \
  "dist/${DMG_NAME}" >/dev/null

echo "built: $APP"
echo "built: dist/${DMG_NAME}"
ls -lh "dist/${DMG_NAME}"
