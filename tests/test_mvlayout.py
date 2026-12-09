"""Layout math shared by the preview and ffmpeg: bands, 16:9 tiles, presets, font fallback."""
from __future__ import annotations

import json
import sys
import unittest
from datetime import date
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

import mvlayout  # noqa: E402
import multiview  # noqa: E402


class LayoutMath(unittest.TestCase):
    def test_tiles_are_16_by_9_and_the_frame_is_taller(self):
        frame = mvlayout.compute_layout(9, mvlayout.default_spec(), preview=False)
        self.assertEqual(frame.cols, 3)
        self.assertEqual((frame.tile_w, frame.tile_h), (640, 360))
        self.assertEqual(frame.tile_w * 9, frame.tile_h * 16)
        self.assertEqual(frame.width, 1920)
        self.assertGreater(frame.header_h, 0)
        self.assertEqual(frame.height, frame.header_h + 3 * frame.tile_h)
        self.assertEqual(frame.width % 2, 0)
        self.assertEqual(frame.height % 2, 0)
        self.assertEqual(frame.tiles[0].y, frame.header_h)
        self.assertEqual(frame.tiles[1].x, frame.tile_w)

    def test_preview_is_half_of_full(self):
        full = mvlayout.compute_layout(9, mvlayout.default_spec(), preview=False)
        prev = mvlayout.compute_layout(9, mvlayout.default_spec(), preview=True)
        self.assertEqual(prev.width * 2, full.width)
        self.assertEqual(prev.tile_w * 2, full.tile_w)
        self.assertEqual(prev.tile_h * 2, full.tile_h)
        self.assertEqual(prev.header_h * 2, full.header_h)
        self.assertEqual(prev.height * 2, full.height)

    def test_four_by_four_stays_even(self):
        frame = mvlayout.compute_layout(12, mvlayout.default_spec(), preview=False)
        self.assertEqual(frame.cols, 4)
        self.assertEqual(frame.tile_w * 9, frame.tile_h * 16)
        self.assertEqual(frame.width % 2, 0)
        self.assertEqual(frame.height % 2, 0)
        prev = mvlayout.compute_layout(12, mvlayout.default_spec(), preview=True)
        self.assertEqual(prev.width % 2, 0)
        self.assertEqual(prev.height % 2, 0)

    def test_anchor_matches_the_expression(self):
        frame = mvlayout.compute_layout(6, mvlayout.default_spec(), preview=True, folder_name="10-23-26")
        for label in frame.labels:
            x, y = mvlayout.anchor_xy(label.x_expr, label.y_expr, width=frame.width, text_w=180, text_h=28)
            if label.align == "right":
                self.assertEqual(x, frame.width - 180 - frame.margin)
            elif label.align == "center":
                self.assertEqual(x, (frame.width - 180) // 2)
            else:
                self.assertEqual(x, frame.margin)
            self.assertGreaterEqual(y, 0)
            self.assertLess(y, frame.header_h)

    def test_default_preset_has_no_timecode_prefix(self):
        spec = mvlayout.default_spec()
        blob = json.dumps(mvlayout.spec_to_dict(spec))
        self.assertNotIn("REC TC", blob)
        text, day, tc = spec.items
        self.assertEqual((text.kind, text.text, text.align), ("text", "Three Ribbon Studios", "left"))
        self.assertEqual((day.kind, day.align, day.date_format), ("date", "center", "M-D-YY"))
        self.assertEqual((tc.kind, tc.text, tc.align, tc.zone), ("timecode", "", "right", "header"))
        shipped = mvlayout.load_preset(HERE.parent / "presets" / "three-ribbon.json")
        self.assertEqual(mvlayout.spec_to_dict(shipped), mvlayout.spec_to_dict(spec))

    def test_date_from_the_folder_name(self):
        self.assertEqual(mvlayout.format_date(date(2026, 10, 23), "M-D-YY"), "10-23-26")
        self.assertEqual(mvlayout.resolve_date("Union Jaxx 10-23-26", "folder", "M-D-YY", date(2026, 1, 1)), "10-23-26")
        self.assertEqual(mvlayout.resolve_date("no date here", "folder", "M-D-YY", date(2026, 1, 2)), "1-2-26")
        self.assertEqual(mvlayout.resolve_date("10-23-26", "today", "M-D-YY", date(2026, 3, 4)), "3-4-26")

    def test_round_trip_preset(self):
        spec = mvlayout.default_spec()
        spec.items[0].text = "Café Night"
        spec.items[0].color = "#ffcc00"
        spec.items[2].text = "TC "
        spec.footer_ratio = 0.1
        again = mvlayout.spec_from_dict(mvlayout.spec_to_dict(spec))
        self.assertEqual(again.items[0].text, "Café Night")
        self.assertEqual(again.items[2].text, "TC ")
        self.assertAlmostEqual(again.footer_ratio, 0.1)


class FontFallback(unittest.TestCase):
    def test_unknown_family_uses_dejavu(self):
        path, note = multiview.resolve_font("Not A Real Font 123")
        self.assertIsNotNone(path)
        self.assertTrue(path.is_file())
        self.assertIn("not found", note.lower())
        self.assertIn("DejaVu", note)

    def test_dejavu_resolves_without_a_warning(self):
        path, note = multiview.resolve_font("DejaVu Sans")
        self.assertTrue(str(path).endswith("DejaVuSans.ttf"))
        self.assertEqual(note, "")


if __name__ == "__main__":
    unittest.main()
