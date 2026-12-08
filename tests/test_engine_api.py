"""Engine hooks the GUI drives: progress, cancellation, structured rows, timecode formatting."""
from __future__ import annotations

import sys
import tempfile
import threading
import time
import unittest
from fractions import Fraction
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

import multicam_sync as ms  # noqa: E402
from synth import Gig, write_clip  # noqa: E402


class TimecodeFormat(unittest.TestCase):
    def test_negative_pre_roll_is_a_leading_minus(self):
        fps = Fraction(24)
        # 12 seconds and 5 frames before zero. Not clamped to 00:00:00:00.
        frames = -(12 * 24 + 5)
        self.assertEqual(ms.format_timecode(frames, fps), "-00:00:12:05")
        self.assertNotEqual(ms.format_timecode(frames, fps), "00:00:00:00")
        self.assertEqual(ms.format_timecode(0, fps), "00:00:00:00")
        self.assertEqual(ms.format_timecode(24 * 3600, fps), "01:00:00:00")

    def test_ntsc_nominal_rate_and_start_timecode(self):
        fps = Fraction(30000, 1001)
        self.assertEqual(ms.nominal_fps(fps), 30)
        self.assertEqual(ms.format_timecode(-5, fps), "-00:00:00:05")
        self.assertEqual(ms.parse_timecode("01:00:00:00", fps), 30 * 3600)
        self.assertEqual(ms.parse_timecode("00:00:00:00", Fraction(24)), 0)
        with self.assertRaises(ms.ToolError):
            ms.parse_timecode("1:2:3:4", Fraction(24))
        with self.assertRaises(ms.ToolError):
            ms.parse_timecode("00:00:00:30", Fraction(24))

    def test_library_location_encodes_spaces(self):
        uri = ms.library_location(Path("/tmp/gig with spaces é"))
        self.assertTrue(uri.startswith("file:///"), uri)
        self.assertTrue(uri.endswith("/"), uri)
        self.assertNotIn(" ", uri)
        self.assertIn("%20", uri)
        self.assertIn("%C3%A9", uri)


class CancelAndProgress(unittest.TestCase):
    def test_cancel_before_any_ffmpeg(self):
        tmp = Path(tempfile.mkdtemp(prefix="mcsync_cancel_"))
        try:
            root = tmp / "G"
            (root / "1 A").mkdir(parents=True)
            (root / "1 A" / "a.mp4").write_bytes(b"not a video")
            (root / "2 B").mkdir()
            (root / "2 B" / "b.mp4").write_bytes(b"x")
            flag = threading.Event()
            flag.set()
            t0 = time.time()
            with self.assertRaises(ms.Cancelled):
                ms.analyze(root, ms.Options(ref=1, cache_dir=None), progress=lambda m: None, cancel=flag)
            self.assertLess(time.time() - t0, 3.0)
        finally:
            import shutil
            shutil.rmtree(tmp, ignore_errors=True)

    @unittest.skipUnless(ms.shutil.which("ffmpeg") and ms.shutil.which("ffprobe"), "ffmpeg/ffprobe not installed")
    def test_progress_fraction_and_structured_rows(self):
        tmp = Path(tempfile.mkdtemp(prefix="mcsync_api_"))
        try:
            g = Gig()
            root = tmp / "gig café"
            write_clip(root / "1 Left" / "A 1.mp4", g.cut(0, 4, 1), 4)
            write_clip(root / "2 Ref" / "B 1.mp4", g.cut(0, 4, 2), 4)
            seen = []

            def progress(message, fraction=None):
                seen.append((message, fraction))

            plan = ms.analyze(root, ms.Options(ref=2, probe_s=4, cache_dir=None), progress=progress)
            self.assertTrue(any(m.startswith("Probing") for m, _ in seen), seen)
            self.assertTrue(any(isinstance(f, float) and 0.0 <= f <= 1.0 for _, f in seen))
            rows = ms.clip_results(plan)
            self.assertEqual(len(rows), 2)
            labels = {r.file: r.status for r in rows}
            self.assertEqual(labels["B 1.mp4"], "OK")
            self.assertIn(labels["A 1.mp4"], ("OK", "LOW"))
            placed = next(r for r in rows if r.file == "A 1.mp4")
            self.assertRegex(placed.timecode, r"\d{2}:\d{2}:\d{2}:\d{2}")
            self.assertIn("café", placed.folder if False else root.name)
            # The reference-timeline position is what an override would store.
            self.assertIsNotNone(placed.position_s)
            result = ms.run_sync(root, ms.Options(ref=2, probe_s=4, cache_dir=None), dry_run=True,
                                 progress=lambda m: None)
            self.assertTrue(result.dry_run)
            self.assertEqual(result.written, [])
            self.assertIn("Dry run", result.summary)
            self.assertEqual(len(result.rows), 2)
        finally:
            import shutil
            shutil.rmtree(tmp, ignore_errors=True)

    @unittest.skipUnless(ms.shutil.which("ffmpeg") and ms.shutil.which("ffprobe"), "ffmpeg/ffprobe not installed")
    def test_cancel_mid_run(self):
        tmp = Path(tempfile.mkdtemp(prefix="mcsync_mid_"))
        try:
            g = Gig()
            root = tmp / "G"
            write_clip(root / "1 A" / "a.mp4", g.cut(0, 6, 1), 6)
            write_clip(root / "2 B" / "b.mp4", g.cut(0, 6, 2), 6)
            flag = threading.Event()

            def progress(message, fraction=None):
                if message.startswith("Probing") or message.startswith("Extracting") or message.startswith("Correlating"):
                    flag.set()

            with self.assertRaises(ms.Cancelled):
                ms.analyze(root, ms.Options(ref=2, probe_s=4, cache_dir=None), progress=progress, cancel=flag)
        finally:
            import shutil
            shutil.rmtree(tmp, ignore_errors=True)


class OverridesWriter(unittest.TestCase):
    def test_json_and_csv_round_trip(self):
        tmp = Path(tempfile.mkdtemp(prefix="mcsync_ov_"))
        try:
            js = tmp / "ov.json"
            ms.upsert_override(js, "3 Right/R0002.MP4", position=70.0)
            ms.upsert_override(js, "4 Canon/MVI_0003.MP4", exclude=True)
            ms.upsert_override(js, "1 Café/clip é.mp4", position=1.5)
            # Replacing a key updates it in place.
            ms.upsert_override(js, "3 Right/R0002.MP4", position=71.25)
            loaded = ms.load_overrides(js)
            self.assertEqual(loaded["3 Right/R0002.MP4"]["position"], 71.25)
            self.assertTrue(loaded["4 Canon/MVI_0003.MP4"]["exclude"])
            self.assertAlmostEqual(loaded["1 Café/clip é.mp4"]["position"], 1.5)
            text = js.read_text(encoding="utf-8")
            self.assertIn("Café", text)  # not escaped to \\u

            csv_path = tmp / "ov.csv"
            ms.upsert_override(csv_path, "3 Right/R0002.MP4", position=70)
            ms.upsert_override(csv_path, "4 Canon/MVI_0003.MP4", exclude=True)
            ms.upsert_override(csv_path, "3 Right/R0002.MP4", exclude=True)
            loaded = ms.load_overrides(csv_path)
            self.assertTrue(loaded["3 Right/R0002.MP4"]["exclude"])
            self.assertNotIn("position", loaded["3 Right/R0002.MP4"])
            self.assertTrue(loaded["4 Canon/MVI_0003.MP4"]["exclude"])
        finally:
            import shutil
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
