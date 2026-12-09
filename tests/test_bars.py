"""Gap math, the SMPTE bars movie, and DTD-valid timelines that use it."""
from __future__ import annotations

import shutil
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
from fractions import Fraction
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

import bars  # noqa: E402
import multicam_sync as ms  # noqa: E402
from synth import write_clip  # noqa: E402

DTD = HERE / "data" / "FCPXMLv1_8.dtd"
HAVE_FFMPEG = shutil.which("ffmpeg") and shutil.which("ffprobe")


def placed(name, start, dur, folder="4 GH2 Left"):
    c = ms.Clip(4, Path(folder), Path(folder) / name)
    c.status = "placed"
    c.offset_frames = start
    c.dur_frames = dur
    return c


class GapMath(unittest.TestCase):
    def test_start_middle_and_end_gaps_cover_the_lane(self):
        clips = [placed("a.mp4", 10, 20), placed("b.mp4", 40, 10)]
        spans = bars.lane_spans(clips, 100)
        self.assertEqual([(s.start, s.dur, s.clip is None) for s in spans], [
            (0, 10, True), (10, 20, False), (30, 10, True), (40, 10, False), (50, 50, True),
        ])
        self.assertEqual(sum(s.dur for s in spans), 100)
        cursor = 0
        for s in spans:
            self.assertEqual(s.start, cursor)
            self.assertGreater(s.dur, 0)
            cursor += s.dur
        # Real clips keep their own ranges; bars never land on them.
        real = [(s.start, s.start + s.dur) for s in spans if s.clip is not None]
        holes = [(s.start, s.start + s.dur) for s in spans if s.clip is None]
        for a0, a1 in real:
            for b0, b1 in holes:
                self.assertTrue(a1 <= b0 or b1 <= a0)

    def test_tiled_gap_abuts_and_does_not_exceed_the_media(self):
        pieces = bars.tile_gap(0, 25, 10)
        self.assertEqual(pieces, [(0, 10), (10, 10), (20, 5)])
        self.assertEqual(sum(d for _, d in pieces), 25)
        self.assertTrue(all(d <= 10 for _, d in pieces))

    def test_bars_name(self):
        self.assertEqual(bars.bars_clip_name(4, "4 GH2 Left"), "BARS - 04 GH2 Left")
        self.assertEqual(bars.bars_filename(1080, Fraction(24000, 1001)), "SMPTE_bars_1080p23976.mov")


def _plan(root: Path, fps: Fraction):
    """Two angles. Angle 1 starts late; angle 2 is only the middle, so every kind of gap exists."""
    a = ms.Clip(1, root / "1 Left", root / "1 Left" / "a.mp4")
    b = ms.Clip(2, root / "2 Right", root / "2 Right" / "b.mp4")
    for c, start in ((a, 12), (b, 24)):
        c.status = "placed"
        c.offset_frames = start
        c.dur_frames = 12
        c.fps = fps
        c.width, c.height = 128, 72
        c.duration = 12 / float(fps)
        c.has_audio = True
        c.audio_channels = 1
        c.audio_rate = 48000
    ang1 = ms.Angle(1, root / "1 Left", [a])
    ang2 = ms.Angle(2, root / "2 Right", [b])
    plan = ms.Plan(root, [ang1, ang2], ms.Options(ref=1), fps, 128, 72, False, "single", [])
    plan.duration_frames = 48
    return plan


@unittest.skipUnless(HAVE_FFMPEG, "ffmpeg/ffprobe not installed")
class BarsTimeline(unittest.TestCase):
    def test_clip_and_generator_are_dtd_valid_and_do_not_cover_footage(self):
        tmp = Path(tempfile.mkdtemp(prefix="mcsync_bars_"))
        try:
            fps = Fraction(24)
            write_clip(tmp / "1 Left" / "a.mp4", None, 0.5, fps="24")
            write_clip(tmp / "2 Right" / "b.mp4", None, 0.5, fps="24")
            plan = _plan(tmp, fps)
            path, frames = bars.ensure_bars_media(tmp / "_multicam_sync", 128, 72, fps)
            self.assertTrue(path.is_file())
            again, _ = bars.ensure_bars_media(tmp / "_multicam_sync", 128, 72, fps)
            self.assertEqual(again, path)
            fill = bars.BarsFill(mode="clip", path=path, frames=frames)
            xml = ms.build_fcpxml(plan, "gig", bars=fill)
            out = tmp / "gig.fcpxml"
            out.write_bytes(xml)
            if ms.have_dtd_validator():
                self.assertEqual(ms.validate_dtd(out, DTD), [])
            text = xml.decode()
            self.assertIn("BARS - 01 Left", text)
            self.assertIn("BARS - 02 Right", text)
            self.assertIn("SMPTE_bars_", text)
            self.assertNotIn("<gap ", text)
            root = ET.fromstring(text.split("\n\n", 1)[1])
            # Footage names are still the camera files, and bars sit in the holes only.
            names = [e.get("name") for e in root.iter("asset-clip")]
            self.assertIn("a", names)
            self.assertIn("b", names)
            self.assertTrue(any(n and n.startswith("BARS - ") for n in names))

            gen = bars.BarsFill(mode="generator", frames=plan.duration_frames)
            xml_g = ms.build_fcpxml(plan, "gig", bars=gen)
            gout = tmp / "gen.fcpxml"
            gout.write_bytes(xml_g)
            if ms.have_dtd_validator():
                self.assertEqual(ms.validate_dtd(gout, DTD), [])
            gtext = xml_g.decode()
            self.assertIn("Color Bars.motn", gtext)
            self.assertIn("<video ", gtext)
            mc = ms.build_multicam_fcpxml(plan, "gig", bars=fill)
            mc_path = tmp / "mc.fcpxml"
            mc_path.write_bytes(mc)
            if ms.have_dtd_validator():
                self.assertEqual(ms.validate_dtd(mc_path, DTD), [])
            self.assertEqual(mc.decode().count("<mc-angle "), 2)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class MultiviewBars(unittest.TestCase):
    def test_bars_replace_no_input_only_when_asked(self):
        # Reuse the graph builder's option without a full render: a plan with a leading gap.
        import test_multiview
        import multiview
        _plan = test_multiview._plan
        plan = _plan(12)
        black = multiview.build_multiview_graph(plan, multiview.MultiviewOptions(preview=True, layout=__import__("mvlayout").LayoutSpec(items=[], header_ratio=0, footer_ratio=0)))
        self.assertIn("NO INPUT", black.graph)
        self.assertNotIn("smptehdbars", black.graph)
        bars_opt = multiview.MultiviewOptions(preview=True, gaps="bars", layout=__import__("mvlayout").LayoutSpec(items=[], header_ratio=0, footer_ratio=0))
        colored = multiview.build_multiview_graph(plan, bars_opt)
        self.assertIn("smptehdbars", colored.graph)
        self.assertNotIn("NO INPUT", colored.graph)


if __name__ == "__main__":
    unittest.main()
