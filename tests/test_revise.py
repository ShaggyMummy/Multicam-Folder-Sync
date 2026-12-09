"""Reopen a timeline without syncing again: sidecar, legacy XML, relink, and the multicam-clip alias."""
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
import revise  # noqa: E402

DTD = HERE / "data" / "FCPXMLv1_8.dtd"


def _plan(root: Path) -> ms.Plan:
    fps = Fraction(24)
    a = ms.Clip(1, root / "1 Left", root / "1 Left" / "a.mp4")
    b = ms.Clip(2, root / "05 GH2 Center", root / "05 GH2 Center" / "b.mp4")
    for clip, start, psr in ((a, 0, 40.0), (b, 12, 9.5)):
        clip.status = "placed"
        clip.position = start / float(fps)
        clip.offset_frames = start
        clip.dur_frames = 24
        clip.duration = 1.0
        clip.fps = fps
        clip.width, clip.height = 320, 180
        clip.has_audio = True
        clip.audio_channels = 2
        clip.audio_rate = 48000
        clip.psr = psr
        clip.method = "audio, test"
        clip.probes_ok = 2
        clip.probes_total = 2
    ang1 = ms.Angle(1, a.folder, [a])
    ang2 = ms.Angle(2, b.folder, [b])
    plan = ms.Plan(root, [ang1, ang2], ms.Options(ref=1), fps, 320, 180, False, "single", [], duration_frames=36)
    return plan


def _sig(xml: bytes):
    root = ET.fromstring(xml.decode().split("\n\n", 1)[1])
    rows = []
    for el in root.iter("asset-clip"):
        if (el.get("name") or "").startswith("BARS"):
            continue
        rows.append((el.get("name"), el.get("lane") or "0", el.get("offset"), el.get("duration")))
    return rows


class Revise(unittest.TestCase):
    def test_sidecar_round_trip_and_legacy_and_relink(self):
        tmp = Path(tempfile.mkdtemp(prefix="mcsync_rev_"))
        try:
            root = tmp / "Gig"
            (root / "1 Left").mkdir(parents=True)
            (root / "05 GH2 Center").mkdir()
            (root / "1 Left" / "a.mp4").write_bytes(b"x")
            (root / "05 GH2 Center" / "b.mp4").write_bytes(b"x")
            plan = _plan(root)
            out = tmp / "gig.fcpxml"
            result = ms.publish_plan(plan, output=out, fill_bars=False, experimental=False)
            self.assertTrue((tmp / "gig.mcsync.json").is_file())
            text = out.read_text(encoding="utf-8")
            self.assertIn("com.multicam-folder-sync.sha256", text)
            if ms.have_dtd_validator():
                self.assertEqual(ms.validate_dtd(out, DTD), [])
            loaded, notes = revise.load_timeline(out)
            self.assertEqual(notes, [])
            self.assertAlmostEqual(next(c.psr for c in loaded.clips if c.path.name == "b.mp4"), 9.5)
            self.assertEqual(loaded.opts.ref, 1)
            again = ms.publish_plan(loaded, output=tmp / "gig_rev2.fcpxml", name="gig_rev2",
                                    fill_bars=False, experimental=False)
            self.assertEqual(_sig(out.read_bytes()), _sig((tmp / "gig_rev2.fcpxml").read_bytes()))
            self.assertFalse((tmp / "gig_multicam_experimental.fcpxml").exists())
            # Legacy: no sidecar, so PSR is gone and the status is "loaded".
            (tmp / "gig.mcsync.json").unlink()
            legacy, legacy_notes = revise.load_timeline(out)
            self.assertTrue(any("PSR" in n or "sidecar" in n for n in legacy.warnings + legacy_notes))
            by_name = {c.path.name: c for c in legacy.clips}
            self.assertEqual(by_name["a.mp4"].offset_frames, 0)
            self.assertEqual(by_name["b.mp4"].offset_frames, 12)
            self.assertIsNone(by_name["b.mp4"].psr)
            self.assertEqual(ms.clip_status_label(by_name["b.mp4"]), "loaded")
            # Relink by folder name and file name.
            moved = tmp / "moved gig"
            shutil.copytree(root, moved)
            shutil.rmtree(root)
            relinked, relink_notes = revise.load_timeline(out, relink_root=moved)
            self.assertTrue(all(c.path.is_file() for c in relinked.clips), relink_notes)
            self.assertTrue(str(relinked.clips[0].path).startswith(str(moved)))
            self.assertTrue(result.fcpxml is not None and again.fcpxml is not None)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_revise_keeps_bars_off_and_reverse_unless_asked(self):
        tmp = Path(tempfile.mkdtemp(prefix="mcsync_revflag_"))
        try:
            root = tmp / "Gig"
            (root / "1 Left").mkdir(parents=True)
            (root / "2 Right").mkdir()
            (root / "1 Left" / "a.mp4").write_bytes(b"x")
            (root / "2 Right" / "b.mp4").write_bytes(b"x")
            plan = _plan(root)
            plan.angles[1].folder = root / "2 Right"
            plan.angles[1].clips[0].folder = root / "2 Right"
            plan.angles[1].clips[0].path = root / "2 Right" / "b.mp4"
            plan.opts.reverse_lanes = True
            out = tmp / "gig.fcpxml"
            ms.publish_plan(plan, output=out, fill_bars=False, experimental=False)
            script = str(HERE.parent / "multicam_sync.py")
            rev = subprocess.run([sys.executable, script, "--revise", str(out), "--dtd", str(DTD)],
                                 capture_output=True, text=True)
            self.assertEqual(rev.returncode, 0, rev.stderr)
            written = (tmp / "gig_rev2.fcpxml").read_text(encoding="utf-8")
            self.assertNotIn("BARS - ", written)
            root_xml = ET.fromstring(written.split("\n\n", 1)[1])
            spine_names = [e.get("name") for e in root_xml.find(".//spine") if e.tag == "asset-clip"]
            self.assertEqual(spine_names, ["b"])
            aliased = subprocess.run(
                [sys.executable, script, "--revise", str(out), "--experimental-multicam", "--dry-run"],
                capture_output=True, text=True,
            )
            self.assertEqual(aliased.returncode, 0, aliased.stderr)
            self.assertIn("Dry run", aliased.stdout)
            self.assertFalse((tmp / "gig_rev3.fcpxml").exists())
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_parser_aliases_do_not_change_the_default(self):
        parser = ms.build_parser()
        clip = parser.parse_args(["--revise", "x.fcpxml", "--multicam-clip"])
        self.assertTrue(clip.multicam_clip)
        old = parser.parse_args(["--revise", "x.fcpxml", "--experimental-multicam"])
        self.assertTrue(old.experimental_multicam)
        plain = parser.parse_args(["--revise", "x.fcpxml"])
        self.assertFalse(plain.multicam_clip)
        self.assertFalse(plain.experimental_multicam)
        self.assertFalse(plain.preview_timeline)
        self.assertTrue(plain.fill_bars)
