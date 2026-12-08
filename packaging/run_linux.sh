#!/bin/sh
# Run the desktop window on Linux (CachyOS, or anything else with Python 3.10+).
# Creates .venv in the repo on the first run and reuses it after that.
# ffmpeg and ffprobe must already be installed (pacman -S ffmpeg, apt install ffmpeg, ...).
set -e
cd "$(dirname "$0")/.."
if [ ! -d .venv ]; then
  python3 -m venv .venv
  .venv/bin/pip install --upgrade pip
  .venv/bin/pip install -r requirements.txt
fi
exec .venv/bin/python gui.py "$@"
