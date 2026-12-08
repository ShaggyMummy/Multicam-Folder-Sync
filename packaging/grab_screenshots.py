#!/usr/bin/env python3
"""Headless screenshots of the window for the README. QT_QPA_PLATFORM=offscreen."""
from __future__ import annotations

import os
import sys
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from PySide6.QtWidgets import QApplication  # noqa: E402

import multicam_sync as ms  # noqa: E402
from gui import MainWindow  # noqa: E402


def main() -> None:
    out = ROOT / "docs" / "screenshots"
    out.mkdir(parents=True, exist_ok=True)
    gig = Path("/tmp/Union Jaxx")
    if gig.exists():
        import shutil
        shutil.rmtree(gig)
    names = ["1 Q2n Left", "2 Q2n Drums", "3 Q2n Right", "4 Canon Left", "5 Canon Center", "6 Canon Right"]
    for i, name in enumerate(names, start=1):
        d = gig / name
        d.mkdir(parents=True)
        for n in range(1, 3 if i != 5 else 4):
            (d / f"C000{n}.MP4").write_bytes(b"")
    app = QApplication([])
    win = MainWindow(settings_path=Path("/tmp/mcsync_shot_gui.json"))
    win.resize(1240, 1320)
    win.log.setMaximumHeight(64)
    win.table.setMinimumHeight(210)
    win.set_folder(gig)
    win.tiles[4].click()
    win.multiview.setChecked(True)
    win.preview.setChecked(True)
    win.overlay_on.setChecked(True)
    win.overlay_text.setText(gig.name)
    win.tc_on.setChecked(True)
    rows = [
        ms.ClipResult(1, 1, "1 Q2n Left", "C0001.MP4", "1 Q2n Left/C0001.MP4", "OK", 4.0, "00:00:04:00", 48.2, 3, 3, 8, "", "audio", ""),
        ms.ClipResult(5, 5, "5 Canon Center", "C0001.MP4", "5 Canon Center/C0001.MP4", "OK", 0.0, "00:00:00:00", None, 0, 0, None, "", "reference", ""),
        ms.ClipResult(3, 3, "3 Q2n Right", "C0002.MP4", "3 Q2n Right/C0002.MP4", "LOW", 90.5, "00:01:30:12", 9.4, 1, 3, 40, "low confidence; check this clip in Resolve", "audio", ""),
        ms.ClipResult(6, 6, "6 Canon Right", "C0002.MP4", "6 Canon Right/C0002.MP4", "FLAG", None, "", 6.1, 0, 3, None, "no slice matched the reference", "", ""),
    ]
    win.show_rows(rows)
    win.progress.setValue(1000)
    win._log("Dry run finished. 11 clips placed, 1 LOW, 1 flagged.")
    win.show()
    app.processEvents()
    shot = win.grab()
    dest = out / "window.png"
    shot.save(str(dest))
    print(f"wrote {dest} {dest.stat().st_size} bytes {shot.width()}x{shot.height()}")


if __name__ == "__main__":
    main()
