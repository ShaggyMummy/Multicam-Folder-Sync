#!/bin/bash
# Build an unsigned Multicam Folder Sync.app on the Mac Pro (or any Mac).
# Run this on macOS. A Linux machine cannot produce a .app that opens on Monterey.
#
#   cd /path/to/multicam-folder-sync
#   packaging/build_macos.sh
#
# The .app lands in dist/. It is not signed and not notarized. The first time
# you open it, macOS Gatekeeper will refuse a normal double-click:
#   1. Right-click dist/Multicam Folder Sync.app
#   2. Choose Open
#   3. Confirm Open in the dialog
# After that one confirmation, double-click works.
# ffmpeg and ffprobe still need to be on PATH (for example /usr/local/bin).
# The .app does not bundle them.
set -euo pipefail
cd "$(dirname "$0")/.."
python3 -m pip install --upgrade pip
python3 -m pip install -r requirements.txt pyinstaller
python3 -m PyInstaller \
  --noconfirm \
  --windowed \
  --name "Multicam Folder Sync" \
  --osx-bundle-identifier com.local.multicam-folder-sync \
  --add-data "fonts/DejaVuSans.ttf:fonts" \
  --add-data "fonts/LICENSE:fonts" \
  gui.py
echo
echo "Built dist/Multicam Folder Sync.app"
echo "First launch: right-click the app > Open (Gatekeeper), then Open."
