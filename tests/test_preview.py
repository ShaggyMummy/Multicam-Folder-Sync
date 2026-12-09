"""Multicam-Preview: transform math against the layout, name stripping, overlay alpha, DTD."""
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

import mvlayout  # noqa: E402
import preview_timeline as preview  # noqa: E402
import multicam_sync as ms  # noqa: E402

DTD = HERE / "data" / "FCPXMLv1_8.dtd"
HAVE_FFMPEG = shutil.which("ffmpeg") and shutil.which("ffprobe")


class NamesAndTransforms(unittest.TestCase):
    def test_strip_leading_number(self):
        self.assertEqual(mvlayout.strip_angle_name("05 GH2 Center"), "GH2 Center")
        self.assertEqual(mvlayout.strip_angle_name("05_GH2"), "GH2")
        self.assertEqual(mvlayout.strip_angle_name("05-GH2"), "GH2")
        self.assertEqual(mvlayout.strip_angle_name("05.GH2"), "GH2")
        self.assertEqual(mvlayout.strip_angle_name("1 Q2n Left"), "Q2n Left")
        self.assertEqual(mvlayout.strip_angle_name("Center"), "Center")
        self.assertEqual(mvlayout.strip_angle_name("05"), "05")

    def test_tiles_land_on_the_layout_for_3x3_4x4_and_custom_bands(self):
        cases = []
        cases.append(mvlayout.compute_layout(9, mvlayout.default_spec()))
        cases.append(mvlayout.compute_layout(12, mvlayout.default_spec()))
        custom = mvlayout.default_spec()
        custom.header_ratio = 0.4
        custom.footer_ratio = 0.18
        cases.append(mvlayout.compute_layout(9, custom))
        cases.append(mvlayout.compute_layout(16, custom))
        for frame in cases:
            for rect in frame.tiles:
                for clip_w, clip_h in ((1920, 1080), (1440, 1080), (1280, 720)):
                    pos_x, pos_y, scale_x, scale_y = preview.tile_transform(rect, frame, clip_w, clip_h)
                    cx, cy, shown_w, shown_h = preview.placed_box(
                        pos_x, pos_y, scale_x, scale_y, frame, clip_w, clip_h,
                    )
                    self.assertAlmostEqual(cx, rect.x + rect.w / 2, delta=0.05)
                    self.assertAlmostEqual(cy, rect.y + rect.h / 2, delta=0.05)
                    contain = min(rect.w / clip_w, rect.h / clip_h)
                    self.assertAlmostEqual(shown_w, clip_w * contain, delta=0.05)
                    self.assertAlmostEqual(shown_h, clip_h * contain, delta=0.05)
                    self.assertAlmostEqual(scale_x, scale_y, delta=1e-9)

    def test_tile_labels_use_the_stripped_name_and_can_opt_into_numbers(self):
        spec = mvlayout.default_spec()
        frame = mvlayout.compute_layout(2, spec, angle_names=["05 GH2 Center", "2 Wide"])
        self.assertEqual([lab.text for lab in frame.tile_labels], ["GH2 Center", "Wide"])
        spec.tile_label.numbered = True
        numbered = mvlayout.compute_layout(2, spec, angle_names=["05 GH2 Center", "2 Wide"])
        self.assertEqual(numbered.tile_labels[0].text, "1  05 GH2 Center")
        spec.tile_label.enabled = False
        self.assertEqual(mvlayout.compute_layout(2, spec, angle_names=["05 GH2 Center"]).tile_labels, [])

    def test_fusion_position_is_in_the_header_and_start_tc_counts_preroll(self):
        frame = mvlayout.compute_layout(9, mvlayout.default_spec())
        place = preview.fusion_placement(frame, text_w=200, text_h=28)
        self.assertIsNotNone(place)
        self.assertGreater(place["x"], 0.7)
        self.assertGreater(place["y"], 0.9)
        self.assertAlmostEqual(place["size"], place["font_px"] / frame.height)
        fps = Fraction(24)
        clip = ms.Clip(1, Path("1 Left"), Path("1 Left/a.mp4"))
        clip.status = "placed"
        clip.offset_frames = 12 * 24 + 5
        clip.dur_frames = 24
        plan = ms.Plan(Path("gig"), [ms.Angle(1, Path("1 Left"), [clip])], ms.Options(ref=1),
                       fps, 320, 180, False, "single", [], duration_frames=400)
        self.assertEqual(preview.fusion_start_tc(plan, "00:00:00:00"), "-00:00:12:05")
        self.assertEqual(preview.fusion_start_tc(plan, "01:00:00:00"), "00:59:47:19")


@unittest.skipUnless(HAVE_FFMPEG, "ffmpeg/ffprobe not installed")
class PreviewFile(unittest.TestCase):
    def test_png_and_fcpxml(self):
        tmp = Path(tempfile.mkdtemp(prefix="mcsync_preview_"))
        try:
            root = tmp / "Gig"
            (root / "1 Left").mkdir(parents=True)
            (root / "2 Right").mkdir()
            (root / "1 Left" / "a.mp4").write_bytes(b"x")
            (root / "2 Right" / "b.mp4").write_bytes(b"x")
            fps = Fraction(24)
            clips = []
            for number, folder, start in ((1, "1 Left", 0), (2, "2 Right", 12)):
                clip = ms.Clip(number, root / folder, root / folder / ("a.mp4" if number == 1 else "b.mp4"))
                clip.status = "placed"
                clip.offset_frames = start
                clip.dur_frames = 24
                clip.duration = 1
                clip.fps = fps
                clip.width, clip.height = 320, 180
                clip.has_audio = True
                clip.audio_channels = 2
                clip.audio_rate = 48000
                clip.position = start / 24
                clips.append(clip)
            plan = ms.Plan(
                root,
                [ms.Angle(1, clips[0].folder, [clips[0]]), ms.Angle(2, clips[1].folder, [clips[1]])],
                ms.Options(ref=1), fps, 320, 180, False, "single", [], duration_frames=36,
            )
            out = tmp / "gig_multicam_preview.fcpxml"
            files, guide = preview.write_preview(plan, out, bars=None, tc_start="00:00:00:00")
            png = out.with_suffix(".png")
            self.assertIn(png, files)
            probe = subprocess.run(
                ["ffprobe", "-v", "error", "-select_streams", "v:0",
                 "-show_entries", "stream=width,height,pix_fmt", "-of", "default=nw=1", str(png)],
                capture_output=True, text=True, check=True,
            )
            frame = mvlayout.compute_layout(2, mvlayout.default_spec(), angle_names=["1 Left", "2 Right"])
            self.assertIn(f"width={frame.width}", probe.stdout)
            self.assertIn(f"height={frame.height}", probe.stdout)
            self.assertIn("pix_fmt=rgba", probe.stdout)
            raw = subprocess.check_output([
                "ffmpeg", "-v", "error", "-i", str(png), "-f", "rawvideo", "-pix_fmt", "rgba", "pipe:1",
            ])
            def pixel(x, y):
                i = (y * frame.width + x) * 4
                return raw[i:i + 4]
            self.assertEqual(pixel(4, 4)[3], 255)
            tile = frame.tiles[0]
            self.assertEqual(pixel(tile.x + tile.w // 2, tile.y + tile.h // 2)[3], 0)
            xml = out.read_bytes()
            if ms.have_dtd_validator():
                self.assertEqual(ms.validate_dtd(out, DTD), [])
            root_xml = ET.fromstring(xml.decode().split("\n\n", 1)[1])
            self.assertIn("Multicam-Preview", root_xml.find("library/event/project").get("name"))
            self.assertEqual(root_xml.find(".//sequence").get("format") is not None, True)
            fmt = {el.get("id"): el for el in root_xml.iter("format")}
            seq_fmt = fmt[root_xml.find(".//sequence").get("format")]
            self.assertEqual((seq_fmt.get("width"), seq_fmt.get("height")), (str(frame.width), str(frame.height)))
            transforms = list(root_xml.iter("adjust-transform"))
            self.assertGreaterEqual(len(transforms), 2)
            self.assertIn("Position X:", guide)
            self.assertIn("Start TC:", guide)
            # Reference audio stays up; the other angle is muted.
            muted = [el for el in root_xml.iter("asset-clip") if el.find("adjust-volume") is not None]
            self.assertTrue(muted)
            self.assertTrue(any(el.get("name") == "a" and el.find("adjust-volume") is None
                                for el in root_xml.find(".//spine")))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
