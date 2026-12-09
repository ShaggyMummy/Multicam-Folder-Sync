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
import mvlayout

FULL = (mvlayout.FULL_GRID_WIDTH, 1080)
PREVIEW = (mvlayout.PREVIEW_GRID_WIDTH, 540)


@dataclass
class MultiviewOptions:
    """What to burn and how big the grid is.

    `layout` is the band-and-items description. When it is omitted, the shipped
    Three Ribbon preset is used. The older overlay_* and timecode flags still
    adjust that preset so existing commands keep working.
    """
    preview: bool = False
    overlay_text: str = ""
    overlay_vpos: str = ""             # top | bottom, empty = leave the preset alone
    overlay_hpos: str = ""             # left | center | right
    overlay_size: int = 0              # 0 = leave the preset's sizes
    timecode: bool = False
    tc_start: str = "00:00:00:00"      # timecode of the reference angle's first frame
    tc_prefix: str = ""                # drawn only when non-empty; the preset's prefix is empty
    gaps: str = "black"                # black (NO INPUT) or bars (SMPTE in empty tiles)
    tc_vpos: str = ""
    tc_hpos: str = ""
    output: Optional[Path] = None
    layout: Optional[mvlayout.LayoutSpec] = None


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
    frame: Optional["mvlayout.FrameLayout"] = None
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


def bundled_font() -> Optional[Path]:
    for d in _bundle_dirs():
        p = d / "DejaVuSans.ttf"
        if p.is_file():
            return p
    return None


def font_file_for_family(family: str) -> Optional[Path]:
    """The font file for a family name, via fontconfig or, on a Mac, CoreText.

    Returns None when the family is not actually installed. fontconfig's fc-match
    always answers with some font, so a different family is treated as a miss.
    """
    family = (family or "").strip()
    if not family:
        return None
    if shutil.which("fc-match"):
        try:
            got = subprocess.run(["fc-match", "-f", "%{family}\n%{file}\n", family],
                                 capture_output=True, text=True, timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            got = None
        if got and got.returncode == 0:
            lines = [ln.strip() for ln in got.stdout.splitlines() if ln.strip()]
            if len(lines) >= 2 and Path(lines[-1]).is_file():
                # fc-match reports the family it resolved. A fallback has a different name.
                if family.lower() in lines[0].lower() or lines[0].lower() in family.lower():
                    return Path(lines[-1])
    if sys.platform == "darwin":
        return _coretext_font_file(family)
    return None


def _coretext_font_file(family: str) -> Optional[Path]:
    """Best-effort file lookup through CoreText. A missing framework just returns None."""
    try:
        import ctypes
        ct = ctypes.cdll.LoadLibrary("/System/Library/Frameworks/CoreText.framework/CoreText")
        cf = ctypes.cdll.LoadLibrary("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
    except OSError:
        return None
    try:
        cf.CFStringCreateWithCString.restype = ctypes.c_void_p
        cf.CFStringCreateWithCString.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_uint32]
        ct.CTFontCreateWithName.restype = ctypes.c_void_p
        ct.CTFontCreateWithName.argtypes = [ctypes.c_void_p, ctypes.c_double, ctypes.c_void_p]
        ct.CTFontCopyAttribute.restype = ctypes.c_void_p
        ct.CTFontCopyAttribute.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        cf.CFURLGetFileSystemRepresentation.restype = ctypes.c_bool
        cf.CFURLGetFileSystemRepresentation.argtypes = [ctypes.c_void_p, ctypes.c_bool, ctypes.c_char_p, ctypes.c_long]
        name = cf.CFStringCreateWithCString(None, family.encode("utf-8"), 0x08000100)
        font = ct.CTFontCreateWithName(name, 12.0, None)
        if not font:
            return None
        url_attr = cf.CFStringCreateWithCString(None, b"CTFontURLAttribute", 0x08000100)
        # kCTFontURLAttribute is a public constant; fall back to copying the URL via the name above
        # only works if that string equals the attribute. Use the symbol when the loader has it.
        attr = getattr(ct, "kCTFontURLAttribute", None)
        key = ctypes.cast(attr, ctypes.c_void_p).value if attr else url_attr
        url = ct.CTFontCopyAttribute(font, key)
        if not url:
            return None
        buf = ctypes.create_string_buffer(1024)
        if not cf.CFURLGetFileSystemRepresentation(url, True, buf, 1024):
            return None
        path = Path(buf.value.decode("utf-8"))
        return path if path.is_file() else None
    except Exception:
        return None


def resolve_font(family: Optional[str]) -> Tuple[Optional[Path], str]:
    """A font file for drawtext. An unknown family falls back to the bundled DejaVu Sans."""
    wanted = (family or "").strip()
    bundled = bundled_font()
    if not wanted or wanted.lower() in ("dejavu sans", "dejavu"):
        if bundled is not None:
            return bundled, ""
        found = find_font()
        return found, "" if found else "No font found; burns were skipped."
    path = font_file_for_family(wanted)
    if path is not None:
        return path, ""
    if bundled is not None:
        return bundled, f"Font {wanted!r} was not found; using DejaVu Sans."
    found = find_font()
    note = f"Font {wanted!r} was not found."
    return found, note if found else note + " No fallback font either; burns were skipped."


def options_to_spec(opt: MultiviewOptions) -> mvlayout.LayoutSpec:
    """The layout a render will use. Legacy flags edit the preset instead of replacing it."""
    import copy
    spec = copy.deepcopy(opt.layout) if opt.layout is not None else mvlayout.default_spec()
    if opt.overlay_text:
        texts = [i for i in spec.items if i.kind == "text"]
        if texts:
            texts[0].text = opt.overlay_text
            if opt.overlay_size:
                texts[0].font_size = opt.overlay_size
            if opt.overlay_vpos == "bottom":
                texts[0].zone = "footer"
                spec.footer_ratio = spec.footer_ratio or 0.18
            elif opt.overlay_vpos == "top":
                texts[0].zone = "header"
            if opt.overlay_hpos in ("left", "center", "right"):
                texts[0].align = opt.overlay_hpos
        else:
            spec.items.insert(0, mvlayout.OverlayItem(
                kind="text", text=opt.overlay_text, zone="footer" if opt.overlay_vpos == "bottom" else "header",
                align=opt.overlay_hpos or "left", font_size=opt.overlay_size or 36,
            ))
    if opt.timecode and not any(i.kind == "timecode" for i in spec.items):
        zone = "footer" if opt.tc_vpos == "bottom" else "header"
        spec.items.append(mvlayout.OverlayItem(
            kind="timecode", text=opt.tc_prefix, zone=zone, align=opt.tc_hpos or "right",
        ))
    else:
        for item in spec.items:
            if item.kind != "timecode":
                continue
            if opt.tc_prefix:
                item.text = opt.tc_prefix
            if opt.tc_vpos == "bottom":
                item.zone = "footer"
                spec.footer_ratio = spec.footer_ratio or 0.18
            elif opt.tc_vpos == "top":
                item.zone = "header"
            if opt.tc_hpos in ("left", "center", "right"):
                item.align = opt.tc_hpos
    return spec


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


def _fontcolor(color: str) -> str:
    c = (color or "#ffffff").strip()
    if c.startswith("#") and len(c) == 7:
        return "0x" + c[1:].upper()
    return c or "white"


def _prefix_for_expansion(prefix: str) -> str:
    """A timecode prefix inside drawtext quotes, with expansion left on for the digits."""
    out = []
    for ch in prefix:
        if ch == "\\":
            out.append("\\\\")
        elif ch in ":":
            out.append("\\:")
        elif ch == "'":
            out.append("\\'")
        elif ch == "%":
            out.append("%%")
        else:
            out.append(ch)
    return "".join(out)


def _tc_digits(n0: int, start: int, nominal: int) -> str:
    """Escaped %{eif} expression for the absolute HH:MM:SS:FF of abs(n - n0 + start)."""
    d = f"abs(n-{n0}+{start})"
    return (
        f"%{{eif\\:floor({d}/({nominal}*3600))\\:d\\:2}}"
        f"\\:%{{eif\\:mod(floor({d}/({nominal}*60))\\,60)\\:d\\:2}}"
        f"\\:%{{eif\\:mod(floor({d}/{nominal})\\,60)\\:d\\:2}}"
        f"\\:%{{eif\\:mod({d}\\,{nominal})\\:d\\:2}}"
    )


def _burn_labels(chains: List[str], current: str, frame: mvlayout.FrameLayout, font: Optional[Path],
                 ref_frame: int, start_frames: int, fps, note: str) -> str:
    """Draw every layout item with the expressions compute_layout produced. Returns the last pad name."""
    if font is None or not frame.labels:
        return current
    nominal = ms.nominal_fps(fps)
    digits = _tc_digits(ref_frame, start_frames, nominal)
    threshold = ref_frame - start_frames
    font_esc = escape_drawtext(str(font))
    for i, label in enumerate(frame.labels):
        color = _fontcolor(label.color)
        box = ":box=1:boxcolor=black@0.45:boxborderw=6" if label.box else ""
        common = (f"fontsize={label.font_size}:fontcolor={color}{box}:"
                  f"x={label.x_expr}:y={label.y_expr}")
        if label.kind == "timecode":
            prefix = _prefix_for_expansion(label.text)
            # Two copies so a leading minus can appear without shifting the right edge of the digits.
            # gte covers the non-negative count; lt covers pre-roll. One of them is always off.
            chains.append(
                f"{current}drawtext=fontfile={font_esc}:expansion=normal:text='{prefix}{digits}':{common}:"
                f"enable='gte(n\\,{threshold})'[lb{i}a]"
            )
            chains.append(
                f"[lb{i}a]drawtext=fontfile={font_esc}:expansion=normal:text='{prefix}-{digits}':{common}:"
                f"enable='lt(n\\,{threshold})'[lb{i}b]"
            )
            current = f"[lb{i}b]"
        else:
            chains.append(
                f"{current}" + _drawtext(
                    font, label.text, fontsize=str(label.font_size), fontcolor=color,
                    x=label.x_expr, y=label.y_expr,
                    **({"box": "1", "boxcolor": "black@0.45", "boxborderw": "6"} if label.box else {}),
                ) + f"[lb{i}]"
            )
            current = f"[lb{i}]"
    return current


def build_multiview_graph(plan: ms.Plan, opt: MultiviewOptions, font: Optional[Path] = None) -> FilterGraph:
    """Build the filtergraph for a plan that analyze() has already finalized.

    The grid is the full 3x3 (up to 9 angles) or 4x4 (10-16). Slots with no
    angle stay black. An angle with a gap shows NO INPUT until its clip starts.
    """
    if plan.duration_frames <= 0:
        raise ms.ToolError("Nothing to render: the timeline has no frames.")
    spec = options_to_spec(opt)
    names = [a.name for a in plan.angles]
    frame = mvlayout.compute_layout(
        len(plan.angles), spec, preview=opt.preview, folder_name=plan.root.name,
        sample_tc=opt.tc_start or "00:00:00:00", angle_names=names,
    )
    chosen, font_note = resolve_font(spec.font_family)
    if font is None:
        font = chosen
    note = font_note
    width, height = frame.width, frame.height
    n = len(plan.angles)
    side = frame.cols
    tile_w, tile_h = frame.tile_w, frame.tile_h
    fps = plan.fps
    fps_s = _fps(fps)
    total = plan.duration_frames
    dur_s = float(Fraction(total) / fps)
    fast = "fast_bilinear" if opt.preview else "bilinear"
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
                if opt.gaps == "bars":
                    base = (f"smptehdbars=size={tile_w}x{tile_h}:rate={fps_s}:d={_sec(dur, fps)},"
                            f"format=yuv420p,setsar=1")
                else:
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
    # The header (and optional footer) sit outside the 16:9 grid. pad adds those bands.
    chains.append(
        f"[grid]pad={frame.width}:{frame.height}:0:{frame.header_h}:black[framed]"
    )
    ref_frame = reference_zero_frame(plan)
    start_frames = ms.parse_timecode(opt.tc_start or "00:00:00:00", fps)
    current = "[framed]"
    current = _burn_labels(chains, current, frame, font, ref_frame, start_frames, fps, note)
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
        font=font, font_note=note, ref_frame=ref_frame, start_frames=start_frames, frame=frame,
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


def render_layout_still(spec: mvlayout.LayoutSpec, output: Path, *, n_angles: int = 9, preview: bool = True,
                        folder_name: str = "", angle_names: Optional[List[str]] = None,
                        tc_start: str = "00:00:00:00") -> Path:
    """One real ffmpeg frame of the layout: black tiles, the same bands and burns as the video.

    There is no show footage. It exists so the preview can be checked against ffmpeg's drawing.
    """
    from fractions import Fraction
    n_angles = max(1, min(16, n_angles))
    frame = mvlayout.compute_layout(
        n_angles, spec, preview=preview, folder_name=folder_name, sample_tc=tc_start, angle_names=angle_names,
    )
    font, _note = resolve_font(spec.font_family)
    names = list(angle_names or [])
    chains: List[str] = []
    tags: List[str] = []
    slots = frame.cols * frame.rows
    for i in range(slots):
        base = f"color=c=black:s={frame.tile_w}x{frame.tile_h}:r=24:d=0.08,format=yuv420p,setsar=1"
        if font is not None and i < n_angles:
            label = f"{i + 1}  {names[i]}" if i < len(names) else str(i + 1)
            base += "," + _drawtext(
                font, label, fontsize=str(max(12, frame.tile_h // 11)), fontcolor="white",
                box="1", boxcolor="black@0.55", boxborderw="4", x="8", y="6",
            )
        if font is not None:
            base += ",drawbox=x=1:y=1:w=iw-2:h=ih-2:color=white@0.35:t=1"
        chains.append(f"{base}[t{i}]")
        tags.append(f"[t{i}]")
    layout = "|".join(f"{(i % frame.cols) * frame.tile_w}_{(i // frame.cols) * frame.tile_h}" for i in range(slots))
    chains.append(f"{''.join(tags)}xstack=inputs={slots}:layout={layout}:fill=black[grid]")
    chains.append(f"[grid]pad={frame.width}:{frame.height}:0:{frame.header_h}:black[framed]")
    start = ms.parse_timecode(tc_start or "00:00:00:00", Fraction(24))
    current = _burn_labels(chains, "[framed]", frame, font, 0, start, Fraction(24), "")
    chains.append(f"{current}null[vout]")
    output = Path(output)
    output.parent.mkdir(parents=True, exist_ok=True)
    cmd = ["ffmpeg", "-y", "-nostdin", "-hide_banner", "-filter_complex", ";".join(chains),
           "-map", "[vout]", "-frames:v", "1", str(output)]
    proc = subprocess.run(cmd, capture_output=True)
    if proc.returncode != 0:
        tail = proc.stderr.decode("utf-8", "replace").strip().splitlines()
        raise ms.ToolError(f"Layout still failed: {tail[-1] if tail else proc.returncode}")
    return output
