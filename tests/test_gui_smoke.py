"""Offscreen smoke test: the window builds, the grid follows the folder, the table filters."""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

try:
    from PySide6.QtWidgets import QApplication
except ImportError:  # pragma: no cover
    QApplication = None

import multicam_sync as ms  # noqa: E402


@unittest.skipUnless(QApplication is not None, "PySide6 is not installed")
class GuiSmoke(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_grid_drop_results_and_settings(self):
        from gui import MainWindow

        tmp = Path(tempfile.mkdtemp(prefix="mcsync_gui_"))
        try:
            root = tmp / "Gig Å"
            (root / "1 Café").mkdir(parents=True)
            (root / "1 Café" / "clip 1.mp4").write_bytes(b"x")
            (root / "1 Café" / "clip 2.mp4").write_bytes(b"x")
            (root / "2 Center").mkdir()
            (root / "2 Center" / "b.mov").write_bytes(b"x")
            (root / "notes").mkdir()
            win = MainWindow(settings_path=tmp / "gui.json")
            win.show()
            self.app.processEvents()
            self.assertLessEqual(win.height(), 900)
            self.assertGreaterEqual(win.height(), 600)
            win.set_folder(root)
            self.app.processEvents()
            self.assertIn("Café", win.tile_text(0))
            self.assertIn("2 clips", win.tile_text(0))
            self.assertIn("Center", win.tile_text(1))
            # Default reference is the middle angle; click the first tile to change it.
            win.tiles[0].click()
            self.app.processEvents()
            self.assertEqual(win.ref_number, 1)
            self.assertIn("Å", win.output_edit.text())
            self.assertTrue(win.output_edit.text().endswith(".fcpxml"))

            rows = [
                ms.ClipResult(1, 1, "1 Café", "clip 1.mp4", "1 Café/clip 1.mp4", "OK", 0.0,
                              "00:00:00:00", 40.0, 3, 3, 0.0, "", "audio", str(root / "1 Café" / "clip 1.mp4")),
                ms.ClipResult(2, 2, "2 Center", "late.mp4", "2 Center/late.mp4", "LOW", 1.0,
                              "00:00:01:00", 9.0, 1, 3, 12.0, "low confidence", "audio", "x"),
                ms.ClipResult(2, 2, "2 Center", "bad.mp4", "2 Center/bad.mp4", "FLAG", None,
                              "", 6.0, 0, 3, None, "no slice matched", "", "y"),
            ]
            win.show_rows(rows)
            self.app.processEvents()
            self.assertEqual(win.table.rowCount(), 3)
            win.issues_only.setChecked(True)
            self.app.processEvents()
            self.assertEqual(win.table.rowCount(), 2)
            statuses = {win.table.item(i, 2).text() for i in range(win.table.rowCount())}
            self.assertEqual(statuses, {"LOW", "FLAG"})
            # Settings survive a new window.
            win.min_psr.setValue(6.5)
            win.item_text.setText("Gig Å")
            self.app.processEvents()
            self.assertEqual(win.layout_preview.frame.width, win.layout_preview.frame.width)
            # The preview frame is the same object compute_layout would return for these settings.
            import mvlayout
            spec = win._current_spec()
            expect = mvlayout.compute_layout(2, spec, preview=False, folder_name="Gig Å", sample_tc=win.tc_start.text())
            self.assertEqual((win.layout_preview.frame.width, win.layout_preview.frame.height), (expect.width, expect.height))
            self.assertEqual(win.layout_preview.frame.header_h, expect.header_h)
            self.assertIn("Multicam clip (direct)", win.experimental.text())
            self.assertIn("Multicam-Preview", win.preview_timeline.text())
            self.assertFalse(win.experimental.isChecked())
            self.assertFalse(win.preview_timeline.isChecked())
            self.app.processEvents()
            self.assertLess(abs(win.angles_box.height() - win.settings_scroll.height()), 12)
            win.close()
            again = MainWindow(settings_path=tmp / "gui.json")
            self.assertEqual(again.min_psr.value(), 6.5)
            self.assertEqual(again.layout_spec.items[0].text, "Gig Å")
            self.assertEqual(again.ref_number, 1)
            self.assertLessEqual(again.height(), 900)
            again.close()
        finally:
            import shutil
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
