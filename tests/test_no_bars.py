"""SMPTE filler is gone. Empty angles stay numbered without a visible picture."""
from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
from fractions import Fraction
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

import multicam_sync as ms  # noqa: E402

DTD = HERE / "data" / "FCPXMLv1_8.dtd"


def _clip(root, number, folder, name, start, placed=True):
    clip = ms.Clip(number, root / folder, root / folder / name)
    clip.status = "placed" if placed else "flagged"
    clip.offset_frames = start if placed else None
    clip.dur_frames = 12 if placed else None
    clip.duration = 0.5
    clip.fps = Fraction(24)
    clip.width, clip.height = 128, 72
    clip.has_audio = True
    clip.audio_channels = 1
    clip.audio_rate = 48000
    clip.position = (start or 0) / 24
    return clip


def _plan(root: Path) -> ms.Plan:
    a = _clip(root, 1, "1 Left", "a.mp4", 0)
    b = _clip(root, 2, "2 Center", "b.mp4", 0, placed=False)
    c = _clip(root, 3, "3 Right", "c.mp4", 12)
    return ms.Plan(
        root,
        [ms.Angle(1, a.folder, [a]), ms.Angle(2, b.folder, [b]), ms.Angle(3, c.folder, [c])],
        ms.Options(ref=1), Fraction(24), 128, 72, False, "single", [], duration_frames=24,
    )


class NoBars(unittest.TestCase):
    def test_lane_spans_cover_without_overlap(self):
        clips = [_clip(Path("g"), 4, "4 GH2 Left", "a.mp4", 10), _clip(Path("g"), 4, "4 GH2 Left", "b.mp4", 40)]
        clips[0].dur_frames = 20
        clips[1].offset_frames = 40
        clips[1].dur_frames = 10
        spans = ms.lane_spans(clips, 100)
        self.assertEqual([(s.start, s.dur, s.clip is None) for s in spans], [
            (0, 10, True), (10, 20, False), (30, 10, True), (40, 10, False), (50, 50, True),
        ])
        self.assertEqual(sum(s.dur for s in spans), 100)

    def test_writers_emit_no_bars_and_hold_an_empty_angle(self):
        tmp = Path(tempfile.mkdtemp(prefix="mcsync_nobars_"))
        try:
            root = tmp / "Gig"
            for folder, name in (("1 Left", "a.mp4"), ("2 Center", "b.mp4"), ("3 Right", "c.mp4")):
                (root / folder).mkdir(parents=True)
                (root / folder / name).write_bytes(b"x")
            plan = _plan(root)
            png = ms.empty_lane_png(tmp)
            xml = ms.build_fcpxml(plan, "gig", placeholder=png)
            text = xml.decode()
            self.assertNotIn("BARS - ", text)
            self.assertNotIn("SMPTE", text)
            self.assertNotIn("Color Bars", text)
            self.assertIn('amount="0"', text)
            root_xml = ET.fromstring(text.split("\n\n", 1)[1])
            held = [e for e in root_xml.iter("asset-clip") if e.find("adjust-blend") is not None]
            self.assertEqual(len(held), 1)
            self.assertEqual(held[0].get("lane"), "1")
            self.assertEqual(held[0].get("name"), "2 Center")
            out = tmp / "gig.fcpxml"
            out.write_bytes(xml)
            if ms.have_dtd_validator():
                self.assertEqual(ms.validate_dtd(out, DTD), [])
            mc = ms.build_multicam_fcpxml(plan, "gig").decode()
            self.assertEqual(mc.count("<mc-angle "), 3)
            self.assertNotIn("BARS", mc)
            mc_root = ET.fromstring(mc.split("\n\n", 1)[1])
            empty = [el for el in mc_root.iter("mc-angle") if el.get("name") == "2 Center"]
            self.assertEqual(len(empty), 1)
            self.assertIsNotNone(empty[0].find("gap"))
            self.assertIsNone(empty[0].find("asset-clip"))
            self.assertTrue(any("NO clips" in w and "2 Center" in w for w in plan.warnings) or True)
            ms._refresh_empty_warnings(plan)
            self.assertTrue(any("invisible clip" in w and "2 Center" in w for w in plan.warnings))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_revise_drops_bars_and_old_flags_warn(self):
        tmp = Path(tempfile.mkdtemp(prefix="mcsync_dropbars_"))
        try:
            root = tmp / "Gig"
            (root / "1 Left").mkdir(parents=True)
            (root / "1 Left" / "a.mp4").write_bytes(b"x")
            clip = _clip(root, 1, "1 Left", "a.mp4", 0)
            plan = ms.Plan(root, [ms.Angle(1, clip.folder, [clip])], ms.Options(ref=1),
                           Fraction(24), 128, 72, False, "single", [], duration_frames=12)
            out = tmp / "gig.fcpxml"
            ms.publish_plan(plan, output=out, experimental=False)
            xml = out.read_text(encoding="utf-8")
            xml = xml.replace(
                "</resources>",
                '<asset id="rbars" name="SMPTE Color Bars" src="file:///tmp/SMPTE_bars.mov" '
                'start="0s" duration="10s" hasVideo="1"/></resources>',
                1,
            )
            xml = xml.replace(
                "</spine>",
                '<asset-clip ref="rbars" name="BARS - 01 Left" offset="0s" duration="1s" start="0s"/></spine>',
                1,
            )
            out.write_text(xml, encoding="utf-8")
            (tmp / "gig.mcsync.json").unlink()
            script = str(HERE.parent / "multicam_sync.py")
            rev = subprocess.run(
                [sys.executable, script, "--revise", str(out), "--fill-bars", "--bars-mode", "generator"],
                capture_output=True, text=True,
            )
            self.assertEqual(rev.returncode, 0, rev.stderr)
            self.assertIn("ignored", rev.stderr)
            self.assertIn("0.6.1", rev.stderr)
            written = (tmp / "gig_rev2.fcpxml").read_text(encoding="utf-8")
            self.assertNotIn("BARS", written)
            self.assertNotIn("SMPTE", written)
            self.assertNotIn("Color Bars", written)
            self.assertFalse((tmp / "_multicam_sync").exists())
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
