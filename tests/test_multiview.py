"""Multiview filter graph: drawtext escaping, negative timecode, and a short render."""
from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
import unittest
from fractions import Fraction
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

import multicam_sync as ms  # noqa: E402
import multiview  # noqa: E402
from synth import Gig, write_clip  # noqa: E402

HAVE_FFMPEG = shutil.which("ffmpeg") and shutil.which("ffprobe")


def _clip(folder, name, offset, dur, fps=Fraction(24)):
    c = ms.Clip(angle=1, folder=Path(folder), path=Path(folder) / name)
    c.duration = dur / float(fps)
    c.position = offset / float(fps)
    c.offset_frames = offset
    c.dur_frames = dur
    c.status = "placed"
    c.fps = fps
    c.has_audio = True
    c.width, c.height = 128, 72
    return c


def _plan(pre_roll_frames=0):
    """Two angles. The reference's first file starts `pre_roll_frames` into the timeline."""
    fps = Fraction(24)
    total = pre_roll_frames + 24
    ref = _clip("2 Ref", "ref.mp4", pre_roll_frames, 24, fps)
    ref.angle = 2
    early = _clip("1 Left", "early.mp4", 0, total, fps)
    a1 = ms.Angle(1, Path("1 Left"), [early])
    a2 = ms.Angle(2, Path("2 Ref"), [ref])
    plan = ms.Plan(Path("/tmp/gig with spaces"), [a1, a2], ms.Options(ref=2), fps, 128, 72, False, "sequential", [])
    plan.duration_frames = total
    return plan


class EscapeAndTimecode(unittest.TestCase):
    def test_escape_keeps_the_hard_characters(self):
        raw = "Union Jaxx: 100% 'live' a,b[c];d \\ café 日本"
        esc = multiview.escape_drawtext(raw)
        self.assertIn("café", esc)
        self.assertIn("日本", esc)
        self.assertIn("%", esc)
        # Colons and apostrophes are escaped, not left as raw filter syntax.
        self.assertNotRegex(esc, r"(?<!\\):")
        self.assertNotRegex(esc, r"(?<!\\)'")
        self.assertIn("\\:", esc)

    @unittest.skipUnless(HAVE_FFMPEG, "ffmpeg not installed")
    def test_escaped_text_matches_a_textfile_render(self):
        """The escaped filter argument draws the same pixels as the raw string via textfile,
        including the apostrophe, percent, colon, backslash, and accented letters."""
        font = multiview.find_font()
        self.assertIsNotNone(font)
        text = "it's 100% a:b \\ café"
        esc = multiview.escape_drawtext(text)
        vf = (f"drawtext=fontfile={multiview.escape_drawtext(str(font))}:fontsize=36:fontcolor=white:"
              f"x=4:y=8:expansion=none:text={esc}")
        rendered = _raw_frame(vf)
        path = Path(tempfile.mkdtemp()) / "t.txt"
        path.write_text(text, encoding="utf-8")
        vf_file = (f"drawtext=fontfile={font}:fontsize=36:fontcolor=white:x=4:y=8:expansion=none:"
                   f"textfile={path}")
        reference = _raw_frame(vf_file)
        self.assertTrue(np.array_equal(rendered, reference))
        # And it is not the same picture as the string with the apostrophe removed.
        stripped = _raw_frame(
            f"drawtext=fontfile={font}:fontsize=36:fontcolor=white:x=4:y=8:expansion=none:textfile={_write('its 100% a:b \\ café')}"
        )
        self.assertFalse(np.array_equal(rendered, stripped))

    def test_negative_timecode_is_not_clamped(self):
        pre = 12 * 24 + 5
        self.assertEqual(multiview.displayed_tc_frames(0, pre, 0), -pre)
        self.assertEqual(ms.format_timecode(multiview.displayed_tc_frames(0, pre, 0), Fraction(24)), "-00:00:12:05")
        # At the reference's first frame the counter is the start timecode, exactly.
        self.assertEqual(multiview.displayed_tc_frames(pre, pre, 0), 0)
        start = ms.parse_timecode("01:00:00:00", Fraction(24))
        # A one-hour start still counts down through the pre-roll; it does not jump to a minus
        # and it does not clamp. 12s+5f before 01:00:00:00 is 00:59:47:19.
        before = multiview.displayed_tc_frames(0, pre, start)
        self.assertGreater(before, 0)
        self.assertEqual(ms.format_timecode(before, Fraction(24)), "00:59:47:19")
        self.assertEqual(ms.format_timecode(multiview.displayed_tc_frames(pre, pre, start), Fraction(24)), "01:00:00:00")

    def test_filter_graph_has_grid_labels_and_negative_enable(self):
        pre = 12 * 24 + 5
        plan = _plan(pre)
        opt = multiview.MultiviewOptions(
            preview=True, overlay_text="Union Jaxx: 100% 'live'", timecode=True, tc_start="00:00:00:00",
        )
        graph = multiview.build_multiview_graph(plan, opt)
        self.assertEqual((graph.width, graph.height), (graph.frame.width, graph.frame.height))
        self.assertEqual(graph.width, 960)
        self.assertGreater(graph.height, graph.frame.rows * graph.frame.tile_h)
        self.assertIn(f"pad={graph.frame.width}:{graph.frame.height}:0:{graph.frame.header_h}:black", graph.graph)
        for label in graph.frame.labels:
            self.assertIn(f"x={label.x_expr}", graph.graph)
            self.assertIn(f"y={label.y_expr}", graph.graph)
        self.assertNotIn("REC TC", graph.graph)
        self.assertIn("NO INPUT", graph.graph)
        self.assertIn("xstack=inputs=9", graph.graph)
        flat = graph.graph.replace("\\", "")
        self.assertIn("Left", flat)
        self.assertNotIn("1  1 Left", flat)
        numbered = multiview.mvlayout.default_spec()
        numbered.tile_label.numbered = True
        numbered_graph = multiview.build_multiview_graph(
            plan, multiview.MultiviewOptions(preview=True, layout=numbered, timecode=True),
        )
        self.assertIn("1  1 Left", numbered_graph.graph.replace("\\", ""))
        self.assertIn("[vout]", graph.graph)
        self.assertIn("[aout]", graph.graph)
        # The minus sign is enabled for the pre-roll and the expression uses the reference frame.
        self.assertIn(f"lt(n\\,{pre})", graph.graph)
        self.assertIn("eif", graph.graph)
        self.assertIn("expansion=none", graph.graph)
        # User text is escaped, not pasted raw with a quote the parser would eat.
        self.assertIn("100%", graph.graph)
        self.assertNotIn("text=Union Jaxx: 100%", graph.graph)
        self.assertEqual(graph.ref_frame, pre)
        self.assertEqual(len(graph.inputs), 2)

    def test_hour_start_does_not_force_a_minus_on_a_short_preroll(self):
        plan = _plan(12 * 24 + 5)
        opt = multiview.MultiviewOptions(preview=True, timecode=True, tc_start="01:00:00:00")
        graph = multiview.build_multiview_graph(plan, opt)
        # threshold = ref_frame - start_frames, which is negative, so the minus never turns on.
        self.assertIn("lt(n\\,-", graph.graph)

    def test_encoder_falls_back_to_x264_without_videotoolbox(self):
        args = multiview.encoder_args(True, encoders="libx264")
        self.assertIn("libx264", args)
        self.assertIn("veryfast", args)
        mac = multiview.encoder_args(False, encoders="h264_videotoolbox")
        if sys.platform == "darwin":
            self.assertIn("h264_videotoolbox", mac)
        else:
            self.assertIn("libx264", mac)


def _write(text: str) -> Path:
    p = Path(tempfile.mkdtemp()) / "t.txt"
    p.write_text(text, encoding="utf-8")
    return p


def _raw_frame(vf: str) -> np.ndarray:
    r = subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "color=c=black:s=900x60:d=0.04",
         "-vf", vf, "-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "gray", "pipe:1"],
        capture_output=True,
    )
    if r.returncode != 0 or len(r.stdout) != 900 * 60:
        raise AssertionError(r.stderr.decode()[-400:])
    return np.frombuffer(r.stdout, dtype=np.uint8).reshape(60, 900)


@unittest.skipUnless(HAVE_FFMPEG, "ffmpeg not installed")
class RenderShort(unittest.TestCase):
    def test_preview_of_two_short_angles(self):
        tmp = Path(tempfile.mkdtemp(prefix="mcsync_mv_"))
        try:
            g = Gig()
            root = tmp / "Gig Å"
            # The second angle is the reference and starts 0.5s after the first, so the burn has pre-roll.
            write_clip(root / "1 Left" / "A.mp4", g.cut(0, 2.0, 1), 2.0, fps="24")
            write_clip(root / "2 Ref" / "B.mp4", g.cut(0.5, 2.0, 2), 1.5, fps="24")
            plan = ms.analyze(root, ms.Options(ref=2, probe_s=2, cache_dir=None), progress=lambda m: None)
            self.assertGreater(plan.duration_frames, 0)
            out = tmp / "grid.mp4"
            messages = []
            multiview.render_multiview(
                plan,
                multiview.MultiviewOptions(preview=True, timecode=True, overlay_text="Gig Å: 100%"),
                out,
                progress=lambda m, f=None: messages.append((m, f)),
            )
            self.assertTrue(out.exists() and out.stat().st_size > 1000)
            probe = subprocess.run(
                ["ffprobe", "-v", "error", "-show_entries", "format=duration:stream=codec_type,width,height",
                 "-of", "default=nw=1", str(out)],
                capture_output=True, text=True, check=True,
            )
            spec = multiview.options_to_spec(multiview.MultiviewOptions(preview=True, timecode=True, overlay_text="Gig Å: 100%"))
            expect = __import__("mvlayout").compute_layout(2, spec, preview=True, folder_name="Gig Å", sample_tc="00:00:00:00")
            self.assertIn(f"width={expect.width}", probe.stdout)
            self.assertIn(f"height={expect.height}", probe.stdout)
            self.assertIn("codec_type=video", probe.stdout)
            self.assertIn("codec_type=audio", probe.stdout)
            self.assertTrue(any(isinstance(f, float) for _, f in messages))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
