"""Synced multiview: one video of every angle in the Resolve 3x3 or 4x4 grid.

One ffmpeg process reads the source clips and streams the grid out. There is no
per-angle intermediate file. Empty stretches of an angle are black with a
NO INPUT label. The soundtrack is the reference angle only.

A program title and one running timecode are optional drawtext burns.
00:00:00:00 (or whatever --tc-start is) is the first frame of the reference
angle's first file. Footage earlier than that is a leading minus, for example
-00:00:12:05, and is never clamped to zero. The counter is continuous: a start
timecode of 01:00:00:00 makes the reference's first frame read 01:00:00:00, and
a short pre-roll counts down from there (00:59:...); a minus appears only when
the count goes below zero, which with the default start is the whole pre-roll.

Timecode is non-drop. The frame field counts at the rounded timeline rate
(30 for 29.97, 24 for 23.976), the same way an editor's NDF timecode does.
"""
from __future__ import annotations

import shutil
import subprocess
import sys
import threading
from dataclasses import dataclass, field
from fractions import Fraction
from pathlib import Path
from typing import List, Optional, Sequence, Tuple

import multicam_sync as ms

FULL = (1920, 1080)
PREVIEW = (960, 540)


@dataclass
class MultiviewOptions:
    """What to burn and how big the grid is. Paths are filled in by the caller."""
    preview: bool = False
    overlay_text: str = ""
    overlay_vpos: str = "top"          # top | bottom
    overlay_hpos: str = "center"       # left | center | right
    overlay_size: int = 42             # pixels at 1920x1080; preview scales this down
    timecode: bool = False
    tc_start: str = "00:00:00:00"      # timecode of the reference angle's first frame
    tc_vpos: str = "bottom"
    tc_hpos: str = "center"
    output: Optional[Path] = None


@dataclass
class FilterGraph:
    """The argv pieces render_multiview hands to ffmpeg. `graph` is -filter_complex."""
    inputs: List[Path]
    graph: str
    width: int
    height: int
    fps: Fraction
    duration_s: float
    font: Optional[Path]
    font_note: str = ""
    ref_frame: int = 0
    start_frames: int = 0
    text_files: List[Tuple[Path, str]] = field(default_factory=list)


def displayed_tc_frames(output_frame: int, ref_frame: int, start_frames: int) -> int:
    """Signed frame count at this output frame.

    Zero (plus the start timecode) is the first frame of the reference angle's
    first file. Negative means pre-roll. The value is not clamped.
    """
    return start_frames + (output_frame - ref_frame)


def escape_drawtext(text: str) -> str:
    """Escape user text for a drawtext `text=` value inside a filtergraph.

    ffmpeg parses the string twice: once as a filtergraph (commas, quotes,
    brackets) and once as filter options (colons). A literal apostrophe only
    survives when it is escaped at both levels, which is three backslashes in
    the argument ffmpeg actually receives. Use the result UNQUOTED, together
    with expansion=none, so a percent sign stays a percent sign.

    Newlines become spaces. Leading and trailing spaces are kept in this
    string; ffmpeg's option parser trims them, so don't depend on them.
    Unicode is left as UTF-8.
    """
    text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\n", " ")
    inner = []
    for ch in text:
        if ch in "\\:'":
            inner.append("\\" + ch)
        else:
            inner.append(ch)
    # Join before the second pass. Iterating the list would treat "\:" as one item.
    outer = []
    for ch in "".join(inner):
        if ch in "\\':,;[]":
            outer.append("\\" + ch)
        else:
            outer.append(ch)
    return "".join(outer)


def _bundle_dirs() -> List[Path]:
    here = Path(__file__).resolve().parent
    dirs = [here / "fonts"]
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        dirs.append(Path(meipass) / "fonts")
    return dirs


def find_font() -> Optional[Path]:
    """A sans font that exists on this machine.

    Prefers the DejaVu file shipped with the tool, then the usual macOS,
    Linux, and Windows paths, then fontconfig. None of the paths is required;
    a missing font omits the burns instead of failing the render.
    """
    for d in _bundle_dirs():
        bundled = d / "DejaVuSans.ttf"
        if bundled.is_file():
            return bundled
    candidates = [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/TTF/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
        "/usr/share/fonts/liberation/LiberationSans-Regular.ttf",
        "/usr/share/fonts/truetype/freefont/FreeSans.ttf",
        "/usr/share/fonts/truetype/noto/NotoSans-Regular.ttf",
        "/System/Library/Fonts/Supplemental/Arial.ttf",
        "/System/Library/Fonts/Supplemental/Arial Unicode.ttf",
        "/Library/Fonts/Arial.ttf",
        "/System/Library/Fonts/Helvetica.ttc",
        "/System/Library/Fonts/Supplemental/Verdana.ttf",
        "/System/Library/Fonts/SFNS.ttf",
        r"C:\Windows\Fonts\arial.ttf",
        r"C:\Windows\Fonts\segoeui.ttf",
    ]
    for c in candidates:
        if Path(c).is_file():
            return Path(c)
    fc = shutil.which("fc-list")
    if fc:
        for family in ("DejaVu Sans", "Liberation Sans", "Noto Sans", "Arial"):
            try:
                r = subprocess.run([fc, f":family={family}", "file"], capture_output=True, text=True, timeout=5)
            except (OSError, subprocess.TimeoutExpired):
                continue
            for line in r.stdout.splitlines():
                path = line.split(":", 1)[0].strip()
                if path and Path(path).is_file() and "Bold" not in Path(path).name and "Italic" not in Path(path).name:
                    return Path(path)
    return None


def _encoders_text() -> str:
    r = subprocess.run(["ffmpeg", "-hide_banner", "-encoders"], capture_output=True, text=True)
    return r.stdout or ""


def encoder_args(preview: bool, encoders: Optional[str] = None) -> List[str]:
    """VideoToolbox H.264 on macOS when ffmpeg lists it, otherwise libx264 veryfast.

    -allow_sw lets VideoToolbox fall back to software on a 2013 Mac Pro whose GPU
    cannot encode. Preview uses a low bitrate; full size uses a higher one.
    """
    text = _encoders_text() if encoders is None else encoders
    if sys.platform == "darwin" and "h264_videotoolbox" in text:
        bitrate = "2000k" if preview else "10000k"
        return ["-c:v", "h264_videotoolbox", "-b:v", bitrate, "-allow_sw", "1", "-pix_fmt", "yuv420p"]
    crf = "30" if preview else "20"
    return ["-c:v", "libx264", "-preset", "veryfast", "-crf", crf, "-pix_fmt", "yuv420p"]


def reference_zero_frame(plan: ms.Plan) -> int:
    """Output frame where the reference angle's first file begins. That frame is timecode zero."""
    ref = next(a for a in plan.angles if a.number == plan.opts.ref)
    if ref.clips and ref.clips[0].offset_frames is not None:
        return int(ref.clips[0].offset_frames)
    placed = [c for c in ref.clips if c.offset_frames is not None]
    return int(placed[0].offset_frames) if placed else 0


def _segments(clips: Sequence[ms.Clip], total: int):
    """(timeline_start, duration, clip or None, frames to skip at the head of the file)."""
    placed = sorted(
        (c for c in clips if c.status == "placed" and c.offset_frames is not None and (c.dur_frames or 0) > 0),
        key=lambda c: c.offset_frames,
    )
    segs = []
    cur = 0
    for c in placed:
        start, end = int(c.offset_frames), int(c.offset_frames) + int(c.dur_frames)
        if start > cur:
            segs.append((cur, start - cur, None, 0))
        use = max(start, cur)
        if end > use:
            segs.append((use, end - use, c, use - start))
        cur = max(cur, end)
    if cur < total:
        segs.append((cur, total - cur, None, 0))
    if not segs:
        segs.append((0, max(total, 1), None, 0))
    return [s for s in segs if s[1] > 0]


def _sec(frames: int, fps: Fraction) -> str:
    return f"{float(Fraction(frames) / fps):.6f}"


def _fps(fps: Fraction) -> str:
    return f"{fps.numerator}/{fps.denominator}"


def _xy(hpos: str, vpos: str, margin: int, extra: int = 0) -> Tuple[str, str]:
    x = {"left": str(margin), "right": f"w-text_w-{margin}", "center": "(w-text_w)/2"}.get(hpos, "(w-text_w)/2")
    if vpos == "bottom":
        y = f"h-text_h-{margin + extra}"
    else:
        y = str(margin + extra)
    return x, y


def _drawtext(font: Path, text: str, **opts: str) -> str:
    """A drawtext filter. `text` is user-facing and escaped here. expansion=none keeps '%' literal."""
    parts = [
        f"fontfile={escape_drawtext(str(font))}",
        "expansion=none",
        f"text={escape_drawtext(text)}",
    ]
    parts.extend(f"{k}={v}" for k, v in opts.items())
    return "drawtext=" + ":".join(parts)


def _tc_text(n0: int, start: int, nominal: int) -> str:
    """drawtext text='...' for the absolute HH:MM:SS:FF of abs(n - n0 + start).

    The value is already escaped for the option parser and wrapped in single
    quotes, which the filtergraph parser copies through. The minus sign is a
    second drawtext, enabled only while the count is negative.
    """
    d = f"abs(n-{n0}+{start})"
    field = (
        f"%{{eif\\:floor({d}/({nominal}*3600))\\:d\\:2}}"
        f"\\:%{{eif\\:mod(floor({d}/({nominal}*60))\\,60)\\:d\\:2}}"
        f"\\:%{{eif\\:mod(floor({d}/{nominal})\\,60)\\:d\\:2}}"
        f"\\:%{{eif\\:mod({d}\\,{nominal})\\:d\\:2}}"
    )
    return f"text='{field}'"


def build_multiview_graph(plan: ms.Plan, opt: MultiviewOptions, font: Optional[Path] = None) -> FilterGraph:
    """Build the filtergraph for a plan that analyze() has already finalized.

    The grid is the full 3x3 (up to 9 angles) or 4x4 (10-16). Slots with no
    angle stay black. An angle with a gap shows NO INPUT until its clip starts.
    """
    if plan.duration_frames <= 0:
        raise ms.ToolError("Nothing to render: the timeline has no frames.")
    if font is None:
        font = find_font()
    note = "" if font is not None else "No font found (bundled DejaVu, system paths, or fontconfig); labels and burns were skipped."
    preview = opt.preview
    width, height = PREVIEW if preview else FULL
    n = len(plan.angles)
    cols = ms.grid_cols(n)
    side = cols
    tile_w, tile_h = width // side, height // side
    # The last column/row absorbs the remainder so 1920 and 1080 divide cleanly (1920/3 is exact; 4x4 too).
    fps = plan.fps
    fps_s = _fps(fps)
    total = plan.duration_frames
    dur_s = float(Fraction(total) / fps)
    fast = "fast_bilinear" if preview else "bilinear"
    chains: List[str] = []
    inputs: List[Path] = []
    index: dict = {}

    def input_of(clip: ms.Clip) -> int:
        key = id(clip)
        if key not in index:
            index[key] = len(inputs)
            inputs.append(clip.path)
        return index[key]

    label_px = max(13, tile_h // 11)
    gap_px = max(16, tile_h // 8)
    tiles = []
    for slot in range(side * side):
        if slot >= n:
            tag = f"blank{slot}"
            chains.append(
                f"color=c=black:s={tile_w}x{tile_h}:r={fps_s}:d={_sec(total, fps)},format=yuv420p,setsar=1[{tag}]"
            )
            tiles.append(f"[{tag}]")
            continue
        angle = plan.angles[slot]
        pads = []
        for seg_i, (start, dur, clip, skip) in enumerate(_segments(angle.clips, total)):
            pad = f"s{slot}_{seg_i}"
            if clip is None:
                base = f"color=c=black:s={tile_w}x{tile_h}:r={fps_s}:d={_sec(dur, fps)},format=yuv420p,setsar=1"
                if font is not None:
                    base += "," + _drawtext(
                        font, "NO INPUT", fontsize=str(gap_px), fontcolor="white",
                        x="(w-text_w)/2", y="(h-text_h)/2",
                    )
                chains.append(f"{base}[{pad}]")
            else:
                idx = input_of(clip)
                skip_s = _sec(skip, fps)
                dur_s_seg = _sec(dur, fps)
                chains.append(
                    f"[{idx}:v]scale={tile_w}:{tile_h}:force_original_aspect_ratio=decrease:flags={fast},"
                    f"pad={tile_w}:{tile_h}:(ow-iw)/2:(oh-ih)/2:black,setsar=1,fps={fps_s},"
                    f"trim=start={skip_s}:duration={dur_s_seg},setpts=PTS-STARTPTS,format=yuv420p[{pad}]"
                )
            pads.append(f"[{pad}]")
        ang = f"ang{slot}"
        if len(pads) == 1:
            chains.append(f"{pads[0]}null[{ang}]")
        else:
            chains.append(f"{''.join(pads)}concat=n={len(pads)}:v=1:a=0[{ang}]")
        tile = f"tile{slot}"
        if font is not None:
            label = f"{slot + 1}  {angle.name}"
            chains.append(
                f"[{ang}]" + _drawtext(
                    font, label, fontsize=str(label_px), fontcolor="white",
                    box="1", boxcolor="black@0.55", boxborderw="6", x="8", y="6",
                ) + f"[{tile}]"
            )
        else:
            chains.append(f"[{ang}]null[{tile}]")
        tiles.append(f"[{tile}]")

    layout = "|".join(f"{(i % side) * tile_w}_{(i // side) * tile_h}" for i in range(side * side))
    chains.append(f"{''.join(tiles)}xstack=inputs={side * side}:layout={layout}:fill=black[grid]")

    # Program text and the one timecode sit on the finished grid, not on each tile.
    current = "[grid]"
    vpos_same = bool(opt.overlay_text.strip()) and opt.timecode and opt.overlay_vpos == opt.tc_vpos and opt.overlay_hpos == opt.tc_hpos
    overlay_px = opt.overlay_size if not preview else max(14, int(round(opt.overlay_size * PREVIEW[1] / FULL[1])))
    if opt.overlay_text.strip() and font is not None:
        x, y = _xy(opt.overlay_hpos, opt.overlay_vpos, 24)
        chains.append(
            f"{current}" + _drawtext(
                font, opt.overlay_text.strip(), fontsize=str(overlay_px), fontcolor="white",
                box="1", boxcolor="black@0.45", boxborderw="12", x=x, y=y,
            ) + "[titled]"
        )
        current = "[titled]"
    ref_frame = reference_zero_frame(plan)
    start_frames = ms.parse_timecode(opt.tc_start, fps) if opt.timecode else 0
    if opt.timecode:
        if font is None:
            note = (note + " " if note else "") + "Timecode was not burned because no font was found."
        else:
            nominal = ms.nominal_fps(fps)
            tc_px = max(18, height // 27)
            extra = (overlay_px + 18) if vpos_same else 0
            x, y = _xy(opt.tc_hpos, opt.tc_vpos, 24, extra)
            # Leave a column for the minus so the digits don't jump when pre-roll ends.
            sign_w = max(12, int(round(tc_px * 0.55)))
            num_x = x if opt.tc_hpos != "left" else str(24 + sign_w)
            if opt.tc_hpos == "left":
                sign_x = "24"
            elif opt.tc_hpos == "right":
                sign_x = f"w-text_w-{24 + sign_w}"
                num_x = f"w-text_w-{24}"
            else:
                # Center the digits; the minus hangs just to their left and only during pre-roll.
                num_x = "(w-text_w)/2"
                sign_x = f"(w-text_w)/2-{sign_w}"
            threshold = ref_frame - start_frames
            font_esc = escape_drawtext(str(font))
            chains.append(
                f"{current}drawtext=fontfile={font_esc}:{_tc_text(ref_frame, start_frames, nominal)}:"
                f"fontsize={tc_px}:fontcolor=white:box=1:boxcolor=black@0.5:boxborderw=10:"
                f"x={num_x}:y={y}[tcnums]"
            )
            chains.append(
                f"[tcnums]drawtext=fontfile={font_esc}:text='-':expansion=none:fontsize={tc_px}:fontcolor=white:"
                f"box=1:boxcolor=black@0.5:boxborderw=8:x={sign_x}:y={y}:enable='lt(n\\,{threshold})'[vout]"
            )
            current = "[vout]"
    if current != "[vout]":
        chains.append(f"{current}null[vout]")

    # Reference audio, with silence wherever that angle has no clip.
    ref = next(a for a in plan.angles if a.number == plan.opts.ref)
    apads = []
    for seg_i, (start, dur, clip, skip) in enumerate(_segments(ref.clips, total)):
        pad = f"ra{seg_i}"
        dur_s_seg = _sec(dur, fps)
        if clip is not None and clip.has_audio:
            idx = input_of(clip)
            apads.append(
                f"[{idx}:a]aformat=sample_fmts=fltp:channel_layouts=stereo,aresample=48000,"
                f"atrim=start={_sec(skip, fps)}:duration={dur_s_seg},asetpts=PTS-STARTPTS,apad=whole_dur={dur_s_seg}[{pad}]"
            )
        else:
            apads.append(f"anullsrc=channel_layout=stereo:sample_rate=48000:d={dur_s_seg}[{pad}]")
    names = "".join(f"[ra{i}]" for i in range(len(apads)))
    audio_filters = apads
    if len(audio_filters) == 1:
        # The single statement already ends with [ra0]; rename to aout.
        audio_filters[0] = audio_filters[0].rsplit("[", 1)[0] + "[aout]"
        chains.extend(audio_filters)
    else:
        chains.extend(audio_filters)
        chains.append(f"{names}concat=n={len(audio_filters)}:v=0:a=1[aout]")

    return FilterGraph(
        inputs=inputs, graph=";".join(chains), width=width, height=height, fps=fps, duration_s=dur_s,
        font=font, font_note=note, ref_frame=ref_frame, start_frames=start_frames,
    )


def render_multiview(plan: ms.Plan, opt: MultiviewOptions, output: Path, progress=None, cancel=None) -> Path:
    """Run ffmpeg for `plan`. `progress(message, fraction)` gets the render fraction, 0 to 1.

    The process is killed when `cancel` is set. Output is one mp4; sources are only read.
    """
    graph = build_multiview_graph(plan, opt)
    if graph.font_note and progress is not None:
        ms._emit_progress(progress, graph.font_note)
    output = Path(output)
    output.parent.mkdir(parents=True, exist_ok=True)
    cmd = ["ffmpeg", "-y", "-nostdin", "-hide_banner"]
    for src in graph.inputs:
        cmd += ["-i", str(src)]
    cmd += ["-filter_complex", graph.graph, "-map", "[vout]", "-map", "[aout]"]
    cmd += encoder_args(opt.preview)
    audio_br = "128k" if opt.preview else "160k"
    cmd += ["-c:a", "aac", "-b:a", audio_br, "-movflags", "+faststart", "-progress", "pipe:1", "-nostats", str(output)]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    err: List[bytes] = []

    def _drain(pipe, dest):
        try:
            for line in iter(pipe.readline, b""):
                dest.append(line)
        finally:
            pipe.close()

    threading.Thread(target=_drain, args=(proc.stderr, err), daemon=True).start()
    dur_us = max(graph.duration_s, 0.001) * 1_000_000
    assert proc.stdout is not None
    try:
        for raw in iter(proc.stdout.readline, b""):
            if ms._cancelled(cancel):
                proc.kill()
                proc.wait(timeout=10)
                raise ms.Cancelled("Cancelled.")
            line = raw.decode("utf-8", "replace").strip()
            if line.startswith("out_time_us=") and progress is not None:
                try:
                    us = int(line.split("=", 1)[1])
                except ValueError:
                    continue
                if us >= 0:
                    ms._emit_progress(progress, f"Rendering multiview {output.name}", min(1.0, us / dur_us))
    finally:
        if proc.stdout:
            proc.stdout.close()
    rc = proc.wait()
    if ms._cancelled(cancel):
        raise ms.Cancelled("Cancelled.")
    if rc != 0:
        tail = b"".join(err).decode("utf-8", "replace").strip().splitlines()
        detail = tail[-1] if tail else f"ffmpeg exited {rc}"
        raise ms.ToolError(f"Multiview render failed: {detail}")
    if progress is not None:
        ms._emit_progress(progress, f"Rendered {output}", 1.0)
    return output
