"""Tests for multicam_sync.  Run:  python3 -m unittest discover -s tests -v   (needs ffmpeg, numpy; xmllint optional)."""
from __future__ import annotations

import csv
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import xml.etree.ElementTree as ET
from fractions import Fraction
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

import multicam_sync as ms  # noqa: E402
from synth import SR, Gig, colored_noise, write_clip  # noqa: E402

DTD = HERE / "data" / "FCPXMLv1_8.dtd"
FPS = 30000 / 1001
HAVE_FFMPEG = shutil.which("ffmpeg") and shutil.which("ffprobe")


def opts(ref, **kw):
    return ms.Options(ref=ref, cache_dir=None, **kw)


def by_name(plan, name):
    return next(c for c in plan.clips if c.path.name == name)


@unittest.skipUnless(HAVE_FFMPEG, "ffmpeg/ffprobe not installed")
class SyncScenario(unittest.TestCase):
    """6 angles; reference 2 is split in 3 clips; known offsets; missing segment; unrelated audio; no audio."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="mcsync_test_"))
        root = cls.root = cls.tmp / "gig with spaces é"
        g = Gig()
        cls.truth = {}   # file name -> true start (seconds on the reference timeline)

        def clip(folder, fname, t0, t1, seed, **kw):
            gain = kw.pop("gain", 1.0)
            write_clip(root / folder / fname, g.cut(t0, t1, seed, gain=gain), t1 - t0, **kw)
            cls.truth[fname] = t0

        # 2 = reference, split in three
        clip("2 Center", "C0001.MP4", 0.0, 30.0, 11, acodec="aac")
        clip("2 Center", "C0002.MP4", 30.0, 60.0, 12)
        clip("2 Center", "C0003.MP4", 60.0, 90.0, 13)
        # 1: starts after, two clips (the second straddles the boundary of reference clips 2 and 3)
        clip("1 Left Q2n", "Q0001.MP4", 4.0, 34.0, 21, gain=0.5)
        clip("1 Left Q2n", "Q0002.MP4", 34.0, 64.0, 22, gain=2.0, acodec="aac")
        # 3: clip straddling 1/2, plus a clip with unrelated audio (must be flagged)
        clip("3 Right", "R0001.MP4", 10.7, 40.7, 31)
        write_clip(root / "3 Right" / "R0002.MP4", colored_noise(30, 999), 30.0)
        cls.truth["R0002.MP4"] = 70.0
        # 4: starts BEFORE the reference (negative position) and has a missing segment
        clip("4 Canon", "MVI_0001.MP4", -8.4, 21.6, 41)
        clip("4 Canon", "MVI_0002.MP4", 45.0, 75.0, 42)
        # 5: video only (no audio) -> flagged
        write_clip(root / "5 Canon 2" / "MVI_0100.MP4", None, 20.0)
        # 10: natural ordering of folder numbers (10 sorts after 5), another frame offset
        clip("10 Ten", "T001.MOV", 20.123, 50.123, 51)
        (root / "notes").mkdir()
        (root / "notes" / "readme.txt").write_text("not a camera")
        cls.plan = ms.analyze(root, opts(2, probe_s=15.0), progress=lambda m: None)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_angle_order_and_warnings(self):
        self.assertEqual([a.number for a in self.plan.angles], [1, 2, 3, 4, 5, 10])
        self.assertTrue(any("notes" in w and "ignoring" in w for w in self.plan.warnings))
        self.assertTrue(any("not 1.." in w for w in self.plan.warnings))

    def test_reference_sequential(self):
        self.assertIn("sequential", self.plan.ref_method)
        for n, t in (("C0001.MP4", 0), ("C0002.MP4", 30), ("C0003.MP4", 60)):
            self.assertAlmostEqual(by_name(self.plan, n).position, t, delta=0.05)

    def test_offsets_within_one_frame(self):
        tol = 1 / FPS
        placed = {c.path.name: c for c in self.plan.placed()}
        for name in ("Q0001.MP4", "Q0002.MP4", "R0001.MP4", "MVI_0001.MP4", "MVI_0002.MP4", "T001.MOV"):
            self.assertIn(name, placed, name)
            self.assertLess(abs(placed[name].position - self.truth[name]), tol, name)
            self.assertGreater(placed[name].psr, 15, name)

    def test_timeline_frames_shifted(self):
        # the Canon clip starts 8.4 s before the reference, so it defines timeline zero
        c = by_name(self.plan, "MVI_0001.MP4")
        self.assertEqual(c.offset_frames, 0)
        r = by_name(self.plan, "C0001.MP4")
        self.assertAlmostEqual(r.offset_frames / FPS, 8.4, delta=1 / FPS)

    def test_unrelated_and_silent_flagged(self):
        bad = by_name(self.plan, "R0002.MP4")
        self.assertEqual(bad.status, "flagged")
        self.assertTrue(any(k in " ".join(bad.notes) for k in ("unconfirmed", "no slice matched", "conflicts", "weak", "ambiguous")), bad.notes)
        na = by_name(self.plan, "MVI_0100.MP4")
        self.assertEqual(na.status, "flagged")
        self.assertIn("no audio", " ".join(na.notes))

    def test_fcpxml_structure_and_dtd(self):
        xml = ms.build_fcpxml(self.plan, "gig")
        path = self.tmp / "gig.fcpxml"
        path.write_bytes(xml)
        if ms.have_dtd_validator():
            self.assertEqual(ms.validate_dtd(path, DTD), [])
        root = ET.fromstring(xml.decode().split("\n\n", 1)[1])
        assets = {a.get("id"): a for a in root.iter("asset")}
        self.assertEqual(len(assets), len(self.plan.placed()))
        self.assertIn("%20", next(iter(assets.values())).get("src"))      # space in path is URL-encoded
        # lane 0 (spine) = angle 1; connected lanes 1.. follow folder order 2,3,4,10
        spine = root.find(".//spine")
        names0 = [e.get("name") for e in spine if e.tag == "asset-clip"]
        self.assertEqual(names0, ["Q0001", "Q0002"])
        lanes = {}
        for e in spine.iter("asset-clip"):
            if e.get("lane"):
                lanes.setdefault(int(e.get("lane")), []).append(e.get("name"))
        self.assertEqual(lanes[1], ["C0001", "C0002", "C0003"])
        self.assertEqual(lanes[2], ["R0001"])
        self.assertEqual(lanes[3], ["MVI_0001", "MVI_0002"])
        self.assertEqual(lanes[5], ["T001"])      # angle 6 (folder 10); angle 5 is empty (its clip was flagged)
        self.assertTrue(any("angle 5" in w and "NO clips" in w for w in self.plan.warnings))
        self.assertNotIn("R0002", [e.get("name") for e in root.iter("asset-clip")])
        # Resolve 18.6: event must inherit a library, or import fails on line 4.
        lib = root.find("library")
        self.assertIsNotNone(lib)
        self.assertIsNone(root.find("event"))
        self.assertEqual(lib.find("event").find("project").tag, "project")
        loc = lib.get("location")
        self.assertTrue(loc.startswith("file:///"), loc)
        self.assertTrue(loc.endswith("/"), loc)
        self.assertNotIn(" ", loc)
        self.assertIn("%20", loc)
        from urllib.parse import unquote, urlparse
        decoded = unquote(urlparse(loc).path)
        self.assertTrue(decoded.rstrip("/").endswith("gig with spaces é"), decoded)

    def test_experimental_multicam_dtd(self):
        xml = ms.build_multicam_fcpxml(self.plan, "gig")
        path = self.tmp / "gig_mc.fcpxml"
        path.write_bytes(xml)
        if ms.have_dtd_validator():
            self.assertEqual(ms.validate_dtd(path, DTD), [])
        text = xml.decode()
        self.assertEqual(text.count("<mc-angle "), 6)
        root = ET.fromstring(text.split("\n\n", 1)[1])
        self.assertIsNotNone(root.find("library/event/project"))
        self.assertIn("%20", root.find("library").get("location"))
        self.assertTrue(root.find("library").get("location").endswith("/"))

    def test_reverse_lanes(self):
        plan = self.plan
        old = plan.opts.reverse_lanes
        plan.opts.reverse_lanes = True
        try:
            root = ET.fromstring(ms.build_fcpxml(plan, "gig").decode().split("\n\n", 1)[1])
        finally:
            plan.opts.reverse_lanes = old
        spine = root.find(".//spine")
        self.assertEqual([e.get("name") for e in spine if e.tag == "asset-clip"], ["T001"])
        lanes = {int(e.get("lane")) for e in spine.iter("asset-clip") if e.get("lane")}
        self.assertEqual(lanes, {2, 3, 4, 5})      # angle 6 on the spine, angle 5 empty, 4->2 ... 2->4, 1 -> lane 5

    def test_cli_dry_run_and_full_run(self):
        out = self.tmp / "out" / "gig.fcpxml"
        r = subprocess.run([sys.executable, str(HERE.parent / "multicam_sync.py"), str(self.root), "--ref", "2", "--dry-run",
                            "--probe-seconds", "15", "--no-cache", "-o", str(out)], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("Expected multicam viewer layout: 3x3 grid", r.stdout)
        self.assertIn("Dry run: nothing was written", r.stdout)
        self.assertFalse(out.exists())
        r = subprocess.run([sys.executable, str(HERE.parent / "multicam_sync.py"), str(self.root), "--ref", "2",
                            "--probe-seconds", "15", "--no-cache", "-o", str(out), "--experimental-multicam",
                            "--dtd", str(DTD)], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(out.exists())
        self.assertTrue((out.parent / "gig_multicam_experimental.fcpxml").exists())
        if ms.have_dtd_validator():
            self.assertNotIn("DTD check", r.stdout)
        with (out.parent / "gig_sync_report.csv").open() as fh:
            rows = list(csv.DictReader(fh))
        self.assertEqual(len(rows), 11)
        self.assertEqual(next(x for x in rows if x["file"] == "R0002.MP4")["status"], "flagged")
        written = out.read_text(encoding="utf-8")
        self.assertIn("<library ", written)
        self.assertIn('location="file:///', written)
        self.assertIn("%20", written)
        self.assertNotIn("gig with spaces", written.split("location=", 1)[1].split('"', 2)[1])
        experimental = (out.parent / "gig_multicam_experimental.fcpxml").read_text(encoding="utf-8")
        self.assertIn("<library ", experimental)

    def test_override_file(self):
        ovf = self.tmp / "ov.json"
        ovf.write_text(json.dumps({"3 Right/R0002.MP4": 70.0, "5 Canon 2/MVI_0100.MP4": {"exclude": True}}))
        plan = ms.analyze(self.root, opts(2, probe_s=15.0, overrides=ovf), progress=lambda m: None)
        c = by_name(plan, "R0002.MP4")
        self.assertEqual((c.status, c.method), ("placed", "manual"))
        self.assertAlmostEqual(c.position, 70.0)
        self.assertIn("excluded", by_name(plan, "MVI_0100.MP4").method)


@unittest.skipUnless(HAVE_FFMPEG, "ffmpeg/ffprobe not installed")
class ReferenceGapAndTimecode(unittest.TestCase):
    """Reference recorder stopped for 10 s while others kept rolling."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="mcsync_gap_"))
        g = Gig()
        cls.g = g

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def build(self, name, tc):
        root = self.tmp / name
        g = self.g
        write_clip(root / "1 A" / "A1.MP4", g.cut(0, 30, 11), 30, tc="00:00:00:00" if tc else None)
        # TC 00:00:40:00 is frame 1200 = 40.04 s of real time at 29.97, so the audio really starts there
        write_clip(root / "1 A" / "A2.MP4", g.cut(1200 / FPS, 1200 / FPS + 30, 12), 30, tc="00:00:40:00" if tc else None)
        write_clip(root / "2 B" / "B1.MP4", g.cut(20, 50, 21), 30)          # spans the stop
        write_clip(root / "2 B" / "B2.MP4", g.cut(52, 66, 22), 14)
        write_clip(root / "3 C" / "C1.MP4", g.cut(24, 56, 31), 32)          # a second clip spanning the stop
        return root

    def test_audio_bridges_gap(self):
        root = self.build("nottc", tc=False)
        plan = ms.analyze(root, opts(1, probe_s=10.0), progress=lambda m: None)
        a2 = by_name(plan, "A2.MP4")
        self.assertIn("audio-adjusted", a2.method)
        self.assertTrue(any("reference clips moved" in w for w in plan.warnings))
        self.assertAlmostEqual(a2.position, 1200 / FPS, delta=1 / FPS)
        self.assertAlmostEqual(by_name(plan, "B1.MP4").position, 20.0, delta=1 / FPS)
        self.assertAlmostEqual(by_name(plan, "C1.MP4").position, 24.0, delta=1 / FPS)
        self.assertAlmostEqual(by_name(plan, "B2.MP4").position, 52.0, delta=1 / FPS)

    def test_timecode_placement(self):
        root = self.build("tc", tc=True)
        plan = ms.analyze(root, opts(1, probe_s=10.0), progress=lambda m: None)
        self.assertEqual(plan.ref_method, "timecode")
        self.assertAlmostEqual(by_name(plan, "A2.MP4").position, 1200 / FPS, delta=1e-6)
        self.assertAlmostEqual(by_name(plan, "B2.MP4").position, 52.0, delta=1 / FPS)
        xml = ms.build_fcpxml(plan, "x").decode()
        self.assertIn('start="1001/25s"', xml)     # asset start comes from the file's timecode


@unittest.skipUnless(HAVE_FFMPEG, "ffmpeg/ffprobe not installed")
class FrameRatesAndUnicode(unittest.TestCase):
    def test_mixed_fps_unicode_and_override(self):
        tmp = Path(tempfile.mkdtemp(prefix="mcsync_fps_"))
        try:
            g = Gig()
            root = tmp / "Gig ÅÖ 日本"
            write_clip(root / "1 Café" / "Clip é 01.mp4", g.cut(0, 20, 11), 20, fps="25")
            write_clip(root / "2 Zoom" / "ZOOM0001.MP4", g.cut(3, 23, 12), 20, fps="30000/1001")
            plan = ms.analyze(root, opts(1, probe_s=10.0), progress=lambda m: None)
            self.assertEqual(plan.fps, Fraction(25))
            self.assertTrue(any("mixed frame rates" in w for w in plan.warnings))
            self.assertAlmostEqual(by_name(plan, "ZOOM0001.MP4").position, 3.0, delta=0.05)
            plan2 = ms.analyze(root, opts(1, probe_s=10.0, fps=Fraction(30000, 1001)), progress=lambda m: None)
            self.assertEqual(plan2.fps, Fraction(30000, 1001))
            self.assertTrue(any("overrides" in w for w in plan2.warnings))
            xml = ms.build_fcpxml(plan, "x")
            p = tmp / "x.fcpxml"
            p.write_bytes(xml)
            if ms.have_dtd_validator():
                self.assertEqual(ms.validate_dtd(p, DTD), [])
            self.assertIn("%C3%A9", xml.decode())      # unicode path percent-encoded
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


@unittest.skipUnless(HAVE_FFMPEG, "ffmpeg/ffprobe not installed")
class UnionJaxxRegression(unittest.TestCase):
    """Scaled-down copy of the 2026-12-08 field failure: a spanned reference of 8 back-to-back files, long target
    clips spanning 2-3 reference files, one single clip longer than the whole reference (the 3 h Q2n files), a camera
    whose clips must stay in order, and a repeated passage (soundcheck loop) that gives wrong-but-strong matches."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="mcsync_jaxx_"))
        root = cls.root = cls.tmp / "Footage"
        g = Gig(t_min=-60.0, t_max=760.0, seed=5, loops=[(100.0, [300.0, 500.0], 20.0)])
        cls.truth = {}

        def clip(folder, fname, t0, t1, seed, **kw):
            write_clip(root / folder / fname, g.cut(t0, t1, seed, **kw), t1 - t0)
            cls.truth[fname] = t0

        for i in range(8):                                    # reference: 00034..00041 -> here 00034.. (80 s each)
            clip("5 REF", f"{34 + i:05d}.MTS".replace("MTS", "MP4"), 80.0 * i, 80.0 * i + 80.0, 100 + i)
        clip("1 Long", "MVI_0001.MP4", -20.0, 180.0, 11)      # starts before the reference, spans refs 1-3
        clip("1 Long", "MVI_0002.MP4", 180.0, 380.0, 12)      # spans refs 3-5, contains the loop at 300
        clip("1 Long", "MVI_0003.MP4", 380.0, 590.0, 13)      # spans refs 5-8, contains the loop at 500
        clip("2 Single", "ZOOM0001.MP4", -40.0, 680.0, 21)    # one clip longer than the whole reference
        clip("3 Ordered", "C0001.MP4", 240.0, 290.0, 31)
        clip("3 Ordered", "C0002.MP4", 300.0, 320.0, 32)      # ONLY the repeated passage: ambiguous on its own
        clip("3 Ordered", "C0003.MP4", 330.0, 420.0, 33)
        clip("3 Ordered", "C0004.MP4", 420.0, 520.0, 34)
        cls.plan = ms.analyze(root, ms.Options(ref=5, probe_s=10.0, probe_spacing_s=40.0, cache_dir=None),
                              progress=lambda m: None)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_all_placed_within_one_frame(self):
        tol = 1 / FPS
        for name, t in self.truth.items():
            c = by_name(self.plan, name)
            self.assertEqual(c.status, "placed", f"{name}: {c.notes}")
            self.assertLess(abs(c.position - t), tol, f"{name}: {c.position} vs {t}")

    def test_spanned_reference_not_moved(self):
        self.assertIn("consecutive file numbers", self.plan.ref_method)
        for i in range(8):
            c = by_name(self.plan, f"{34 + i:05d}.MP4")
            self.assertAlmostEqual(c.position, 80.0 * i, delta=0.05)
            self.assertNotIn("audio-adjusted", c.method)
        self.assertFalse(any("reference clips moved" in w for w in self.plan.warnings))

    def test_long_clips_have_many_agreeing_slices(self):
        z = by_name(self.plan, "ZOOM0001.MP4")
        self.assertGreaterEqual(z.probes_ok, 5)
        self.assertFalse(z.low_conf)
        self.assertGreaterEqual(by_name(self.plan, "MVI_0002.MP4").probes_ok, 3)

    def test_camera_order_is_monotonic(self):
        pos = [by_name(self.plan, f"C000{i}.MP4").position for i in (1, 2, 3, 4)]
        self.assertEqual(pos, sorted(pos))
        self.assertAlmostEqual(pos[1], 300.0, delta=1 / FPS)       # the loop-only clip lands on the right copy

    def test_debug_probes_output(self):
        opts_ = ms.Options(ref=5, probe_s=10.0, probe_spacing_s=40.0, cache_dir=None, debug=True)
        plan = ms.analyze(self.root, opts_, progress=lambda m: None)
        text = "\n".join(plan.debug)
        self.assertIn("## Reference clips", text)
        self.assertIn("AGREES", text)
        self.assertIn("ZOOM0001.MP4", text)
        self.assertIn("clip\tstatus\tfinal_pos_s\tprobe_kind", text)


@unittest.skipUnless(HAVE_FFMPEG, "ffmpeg/ffprobe not installed")
class ConfidenceAndDrift(unittest.TestCase):
    def test_low_confidence_placed_and_unrelated_left_out(self):
        tmp = Path(tempfile.mkdtemp(prefix="mcsync_conf_"))
        try:
            g = Gig(seed=5)
            root = tmp / "G"
            write_clip(root / "2 R" / "R1.MP4", g.cut(0, 60, 100), 60)
            write_clip(root / "1 A" / "A0.MP4", g.cut(10, 40, 19, noise=8), 30)     # very noisy: PSR ~10, borderline
            write_clip(root / "3 B" / "A1.MP4", g.cut(10, 40, 25, noise=40), 30)    # hopeless
            plan = ms.analyze(root, ms.Options(ref=2, probe_s=15, cache_dir=None), progress=lambda m: None)
            a0, a1 = by_name(plan, "A0.MP4"), by_name(plan, "A1.MP4")
            self.assertEqual(a0.status, "placed")
            self.assertTrue(a0.low_conf)
            self.assertIn("low confidence", " ".join(a0.notes))
            self.assertAlmostEqual(a0.position, 10.0, delta=1 / FPS)
            self.assertLess(a0.psr, 12)
            self.assertEqual(a1.status, "flagged")
            rows = {r["file"]: r for r in ms.report_rows(plan)}
            self.assertEqual(rows["A0.MP4"]["confidence"], "LOW")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_clock_drift_is_reported_not_rejected(self):
        tmp = Path(tempfile.mkdtemp(prefix="mcsync_drift_"))
        try:
            g = Gig(t_min=-10, t_max=800, seed=6)
            root = tmp / "G"
            write_clip(root / "2 R" / "R1.MP4", g.cut(0, 720, 100), 720)
            # a recorder clock running 300 ppm fast: 0.2 s of drift across the 719 s clip
            write_clip(root / "1 A" / "A0.MP4", g.cut(0, 719.0, 11, stretch=3e-4), 719.0)
            plan = ms.analyze(root, ms.Options(ref=2, probe_s=10, probe_spacing_s=60, cache_dir=None), progress=lambda m: None)
            a = by_name(plan, "A0.MP4")
            self.assertEqual(a.status, "placed", a.notes)
            self.assertFalse(a.low_conf, a.notes)
            self.assertTrue(a.drift_ms is not None and 120 < a.drift_ms < 320, a.drift_ms)
            self.assertIn("drifts", " ".join(a.notes))
            self.assertIn("ppm", " ".join(a.notes))
            self.assertLess(abs(a.position - 0.1), 0.06)     # synced at the median: the ends are off by about half the drift
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_tolerance_grows_with_clip_length(self):
        an = ms.Analyzer(Path("."), ms.Options(ref=1))
        c = ms.Clip(1, Path("."), Path("x"))
        c.audio = np.zeros(3 * 3600 * 4000, dtype=np.int16)       # a 3 h clip at 4 kHz
        self.assertGreater(an.tol(c), 4.0)                          # 1 s + 300 ppm of 3 h
        c.audio = np.zeros(30 * 4000, dtype=np.int16)
        self.assertLess(an.tol(c), 1.1)

    def test_cli_debug_probes_file(self):
        tmp = Path(tempfile.mkdtemp(prefix="mcsync_dbg_"))
        try:
            g = Gig(seed=5)
            root = tmp / "G"
            write_clip(root / "2 R" / "R1.MP4", g.cut(0, 60, 100), 60)
            write_clip(root / "1 A" / "A0.MP4", g.cut(10, 55, 11), 45)
            r = subprocess.run([sys.executable, str(HERE.parent / "multicam_sync.py"), str(root), "--ref", "2", "--dry-run",
                                "--debug-probes", "--no-cache", "--probe-seconds", "10", "-o", str(tmp / "out" / "g.fcpxml")],
                               capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)
            dbg = tmp / "out" / "g_probes.txt"
            self.assertTrue(dbg.exists())
            text = dbg.read_text()
            self.assertIn("AGREES", text)
            self.assertIn("## Reference clips", text)
            self.assertIn("g_probes.txt", r.stdout)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class OrderChain(unittest.TestCase):
    """The ordering rule on the real failure: MVI_0317 had a stronger but impossible match at 6133 s."""

    def test_chain_prefers_consistent_hypotheses(self):
        def clip(name, dur):
            c = ms.Clip(7, Path("."), Path(name))
            c.duration = dur
            return c
        seq = [clip("MVI_0316.MP4", 60), clip("MVI_0317.MP4", 60), clip("MVI_0318.MP4", 60), clip("MVI_0319.MP4", 60)]
        H = lambda x, score: ms.Hyp(x, 2, score, [])
        hyps = {id(seq[0]): [H(2714.8, 70)], id(seq[1]): [H(6133.1, 40), H(2775.0, 30)],
                id(seq[2]): [H(2860.2, 30)], id(seq[3]): [H(2919.4, 60)]}
        an = ms.Analyzer(Path("."), ms.Options(ref=1))
        out = an.order_dp(seq, hyps)
        self.assertAlmostEqual(out[id(seq[1])].x, 2775.0)
        self.assertEqual([round(out[id(c)].x) for c in seq], [2715, 2775, 2860, 2919])
        # when no consistent alternative exists the conflicting clip is dropped, never forced
        hyps[id(seq[1])] = [H(6133.1, 40)]
        out = an.order_dp(seq, hyps)
        self.assertIsNone(out[id(seq[1])])
        self.assertIsNotNone(out[id(seq[0])])
        self.assertIsNotNone(out[id(seq[3])])


class ConsensusClusters(unittest.TestCase):
    def test_spurious_votes_do_not_veto(self):
        c = ms.Clip(1, Path("."), Path("x.mp4"))
        pr = [ms.Probe(c, q, 100) for q in (0, 1000, 2000, 3000)]
        mk = lambda p, x, psr: (x, ms.Vote(c, p, 0, psr, x))
        items = [mk(pr[0], 1000.0, 30), mk(pr[1], 1000.3, 25), mk(pr[2], 1000.1, 28),
                 mk(pr[3], 1953.0, 40),                         # strong but alone
                 mk(pr[0], 5000.0, 9), mk(pr[2], 120.0, 11)]
        hyps = ms.cluster_votes(items, 1.0)
        self.assertEqual(hyps[0].support, 3)
        self.assertAlmostEqual(hyps[0].x, 1000.1, delta=0.3)
        self.assertEqual(hyps[1].support, 1)


class FolderRules(unittest.TestCase):
    def test_errors_and_warnings(self):
        tmp = Path(tempfile.mkdtemp(prefix="mcsync_dirs_"))
        try:
            with self.assertRaises(ms.ToolError) as e:
                ms.discover_angles(tmp / "nope")
            self.assertIn("not found", str(e.exception))
            with self.assertRaises(ms.ToolError) as e:
                ms.discover_angles(tmp)
            self.assertIn("No numbered angle folders", str(e.exception))
            (tmp / "1 A").mkdir()
            (tmp / "01 A again").mkdir()
            with self.assertRaises(ms.ToolError) as e:
                ms.discover_angles(tmp)
            self.assertIn("Duplicate angle numbers", str(e.exception))
            shutil.rmtree(tmp / "01 A again")
            (tmp / "extras").mkdir()
            for n in range(2, 19):
                (tmp / f"{n} cam").mkdir()
            angles, warns = ms.discover_angles(tmp)
            self.assertEqual(len(angles), 18)
            self.assertTrue(any("at most 16" in w for w in warns))
            self.assertTrue(any("extras" in w for w in warns))
            self.assertTrue(any("no video files" in w for w in warns))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_natural_sort(self):
        self.assertEqual(sorted(["c10", "c2", "c1"], key=ms.natural_key), ["c1", "c2", "c10"])

    def test_grid_text(self):
        t6 = ms.grid_text([(i, f"cam{i}") for i in range(1, 7)])
        self.assertIn("3x3 grid", t6)
        self.assertEqual(len(t6.splitlines()), 3)
        t12 = ms.grid_text([(i, f"cam{i}") for i in range(1, 13)])
        self.assertIn("4x4 grid", t12)
        self.assertEqual(len(t12.splitlines()), 4)     # header + 3 rows of 4

    def test_missing_ffmpeg_message(self):
        old = os.environ["PATH"]
        os.environ["PATH"] = ""
        try:
            with self.assertRaises(ms.ToolError) as e:
                ms.require_tools()
            self.assertIn("brew install ffmpeg", str(e.exception))
        finally:
            os.environ["PATH"] = old

    def test_bad_ref_and_timecode_math(self):
        self.assertEqual(ms.tc_to_frames("00:01:00;02", Fraction(30000, 1001), True), 1800)
        self.assertEqual(ms.tc_to_frames("01:00:00:00", Fraction(25), False), 90000)


class EngineLongClips(unittest.TestCase):
    """Array-level test: 70-minute reference, 25-minute target starting 17 min in, memory stays small."""

    @unittest.skipUnless(os.environ.get("MCSYNC_SLOW") == "1", "set MCSYNC_SLOW=1 for the 1 h+ test")
    def test_long(self):
        import resource
        rate = 4000
        total = 70 * 60
        rng = np.random.default_rng(5)
        gig = (colored_noise(total + 60, 3, sr=rate) * 20000).astype(np.int16)
        ref = ms.Clip(1, Path("."), Path("ref.mp4"))
        ref.audio = gig[:total * rate]
        tgt = ms.Clip(2, Path("."), Path("t.mp4"))
        start = 17 * 60 + 3.217
        a0 = int(start * rate)
        tgt.audio = (gig[a0:a0 + 25 * 60 * rate].astype(np.float32)
                     + rng.standard_normal(25 * 60 * rate).astype(np.float32) * 2000).astype(np.int16)
        probes = ms.make_probes(tgt, rate, 30.0)
        t0 = time.time()
        ms.correlate([ref.audio], probes, rate, 3.0)
        elapsed = time.time() - t0
        psr, lag = max(max(v) for v in probes[1].results.values())
        pos = (lag - probes[1].q) / rate
        self.assertAlmostEqual(pos, start, delta=0.002)
        self.assertGreater(psr, 20)
        rss_mb = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / (1024 if sys.platform != "darwin" else 1024 * 1024)
        print(f"\nlong test: {elapsed:.1f}s, peak RSS {rss_mb:.0f} MB")
        self.assertLess(rss_mb, 1500)


if __name__ == "__main__":
    unittest.main()
