#!/usr/bin/env python3
"""A Multicam-Preview timeline: the Multiview grid as a real Resolve timeline.

The stacked FCPXML stays the main file. This writes a second file,
``<name>_multicam_preview.fcpxml``, because Resolve 18.6 imports one timeline
per Import Timeline pass (the dialog can list several projects in one file, and
older Resolve builds only offered the last one). A separate file keeps the
timeline Joshua already imports untouched.

Each angle is a lane with the same sync as the main timeline. ``adjust-transform``
puts that lane on its grid tile. FCPXML 1.8 position is a percentage of the
sequence frame height: 100 is the full height, the origin is the center, and
positive Y is up (Apple's DTD: "new x y position as a percentage of frame
height"). Resolve then multiplies that position by the clip's conform-fit
fraction, so the value written here is pre-divided by that fraction. Scale is
a multiplier on the fitted picture, which lands a 16:9 camera on a 16:9 tile.

Camera names are not burned into the video. A transparent PNG, the size of the
layout, holds the header and footer and the tile names, on the top lane.
Timecode is not in the PNG. A static FCP title sits where the timecode item is,
as a placement guide Resolve may or may not turn into text. The running counter
is Joshua's Movable Timecode Fusion title; the sync report prints the Position,
Size, Font, Prefix, and Start TC for it.
"""
from __future__ import annotations

import subprocess
import tempfile
import xml.etree.ElementTree as ET
from fractions import Fraction
from pathlib import Path
from typing import List, Optional, Tuple

import multicam_sync as ms
import mvlayout

BASIC_TITLE_UID = "~/Titles.localized/Bumper:Opener.localized/Basic Title.localized/Basic Title.moti"


def conform_fit(clip_w: float, clip_h: float, seq_w: float, seq_h: float) -> Tuple[float, float]:
    """How much of the sequence frame a Fit conform uses on each axis.

    1 means that axis fills the frame. The picture keeps its aspect, so the
    other axis is smaller. This is the fraction Resolve applies on top of an
    imported FCPXML position.
    """
    if clip_w <= 0 or clip_h <= 0 or seq_w <= 0 or seq_h <= 0:
        return 1.0, 1.0
    source = clip_w / clip_h
    frame = seq_w / seq_h
    if source >= frame:
        return 1.0, frame / source
    return source / frame, 1.0


def tile_transform(rect: mvlayout.Rect, frame: mvlayout.FrameLayout, clip_w: float, clip_h: float):
    """``(pos_x, pos_y, scale_x, scale_y)`` for one tile, in Resolve's FCPXML units.

    The inverse, :func:`placed_box`, returns the pixel center and the displayed
    size. For a 16:9 camera and a 16:9 tile that size is the tile itself.
    """
    fit_w, fit_h = conform_fit(clip_w, clip_h, frame.width, frame.height)
    fitted_w = frame.width * fit_w
    fitted_h = frame.height * fit_h
    if clip_w > 0 and clip_h > 0 and fitted_w > 0 and fitted_h > 0:
        contain = min(rect.w / clip_w, rect.h / clip_h)
        desired_w = clip_w * contain
        desired_h = clip_h * contain
        scale_x = desired_w / fitted_w
        scale_y = desired_h / fitted_h
    else:
        scale_x = scale_y = 1.0
    cx = rect.x + rect.w / 2.0
    cy = rect.y + rect.h / 2.0
    pos_x = (cx - frame.width / 2.0) / frame.height * 100.0
    pos_y = (frame.height / 2.0 - cy) / frame.height * 100.0
    return pos_x / fit_w, pos_y / fit_h, scale_x, scale_y


def placed_box(pos_x: float, pos_y: float, scale_x: float, scale_y: float,
               frame: mvlayout.FrameLayout, clip_w: float, clip_h: float):
    """Where Resolve puts a clip it imported with this transform. Pixels, top-left origin."""
    fit_w, fit_h = conform_fit(clip_w, clip_h, frame.width, frame.height)
    applied_x = pos_x * fit_w
    applied_y = pos_y * fit_h
    cx = frame.width / 2.0 + applied_x / 100.0 * frame.height
    cy = frame.height / 2.0 - applied_y / 100.0 * frame.height
    shown_w = frame.width * fit_w * scale_x
    shown_h = frame.height * fit_h * scale_y
    return cx, cy, shown_w, shown_h


def _num(value: float) -> str:
    text = f"{value:.5f}".rstrip("0").rstrip(".")
    return text if text not in ("", "-", "-0") else "0"


def _pair(a: float, b: float) -> str:
    return f"{_num(a)} {_num(b)}"


def fusion_placement(frame: mvlayout.FrameLayout, *, text_w: float, text_h: float) -> Optional[dict]:
    """Movable Timecode numbers for the layout's timecode item.

    Position X/Y is the center of that text in 0–1 frame coordinates, Y up,
    matching a Text+ published center. Size is the font height as a fraction of
    the frame height. ``text_w`` and ``text_h`` are the drawn string, in pixels.
    """
    label = next((item for item in frame.labels if item.kind == "timecode"), None)
    if label is None:
        return None
    x, y = mvlayout.anchor_xy(label.x_expr, label.y_expr, width=frame.width, text_w=int(text_w), text_h=int(text_h))
    cx = x + text_w / 2.0
    cy = y + text_h / 2.0
    return {
        "x": cx / frame.width,
        "y": 1.0 - (cy / frame.height),
        "size": label.font_size / frame.height if frame.height else 0.0,
        "font_px": label.font_size,
        "font": label.font_family or frame.font_family,
        "prefix": label.text or "",
        "pixel_x": cx,
        "pixel_y": cy,
    }


def fusion_start_tc(plan: ms.Plan, tc_start: str) -> str:
    """Timecode at timeline frame 0, so 00:00:00:00 (or Start TC) lands on the reference's first frame.

    Clip-relative mode: a negative value is the pre-roll before that frame.
    """
    import multiview
    ref_frame = multiview.reference_zero_frame(plan)
    start = ms.parse_timecode(tc_start or "00:00:00:00", plan.fps)
    return ms.format_timecode(start - ref_frame, plan.fps)


def guide_text(plan: ms.Plan, frame: mvlayout.FrameLayout, tc_start: str, *, text_w: float, text_h: float) -> str:
    """The paragraph the report and the README point Joshua at."""
    lines = [
        "Multicam-Preview timeline",
        f"  Picture: {frame.width}x{frame.height} at {ms.fps_label(plan.fps)} fps "
        f"({frame.cols}x{frame.cols} grid, header {frame.header_h}px, footer {frame.footer_h}px).",
        "  Audio: the reference angle only. Other angles are turned down to -96 dB "
        "(Resolve 18.6 does not reliably honor srcEnable on a plain asset-clip).",
        "  Names are on the transparent overlay, not burned into the cameras.",
        "  The FCP title in the header is a static placement guide. It does not count. "
        "If Resolve shows it as a missing title, delete it.",
        "  Running timecode: add your Movable Timecode Fusion title (Text+) in clip-relative mode.",
    ]
    place = fusion_placement(frame, text_w=text_w, text_h=text_h)
    start = fusion_start_tc(plan, tc_start)
    if place is None:
        lines.append("  This layout has no timecode item, so there is no Position to copy.")
        lines.append(f"  Start TC if you add one: {start}")
        return "\n".join(lines)
    lines.append(f"  Position X: {place['x']:.4f}")
    lines.append(f"  Position Y: {place['y']:.4f}")
    lines.append(f"  Size: {place['size']:.4f} of the frame height ({place['font_px']} px at this resolution)")
    lines.append(f"  Font: {place['font'] or 'DejaVu Sans'}")
    lines.append(f"  Prefix: {place['prefix']!r}")
    lines.append(f"  Start TC: {start}")
    lines.append("  00:00:00:00 (plus that prefix) is the first frame of the reference angle's first file.")
    return "\n".join(lines)


def _measure(font: Path, text: str, size: int) -> Tuple[int, int]:
    """Pixel size of a drawtext string. Falls back to a DejaVu-ish estimate if ffmpeg cannot measure it."""
    if not text:
        return max(1, size), max(1, size)
    try:
        width, height = 900, 160
        with tempfile.TemporaryDirectory(prefix="mcsync_tc_") as folder:
            path = Path(folder) / "t.txt"
            path.write_text(text, encoding="utf-8")
            cmd = [
                "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                "-f", "lavfi", "-i", f"color=c=black:s={width}x{height}:d=0.04",
                "-vf",
                f"drawtext=fontfile={font}:fontsize={size}:fontcolor=white:textfile={path}:x=8:y=20",
                "-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1",
            ]
            raw = subprocess.check_output(cmd, timeout=30)
        xs, ys = [], []
        for y in range(height):
            row = raw[y * width * 3:(y + 1) * width * 3]
            for x in range(width):
                if row[x * 3] > 40:
                    xs.append(x)
                    ys.append(y)
        if xs:
            return max(1, max(xs) - min(xs) + 1), max(1, max(ys) - min(ys) + 1)
    except (OSError, subprocess.SubprocessError, subprocess.TimeoutExpired):
        pass
    return max(1, int(round(len(text) * size * 0.55))), max(1, int(round(size * 0.8)))


class _Ids:
    def __init__(self):
        self.n = 0

    def __call__(self, kind: str = "r") -> str:
        self.n += 1
        return f"{kind}{self.n}"


def render_overlay(frame: mvlayout.FrameLayout, path: Path, font: Optional[Path]) -> Path:
    """RGBA PNG the size of the layout. Header and footer are opaque; the grid is clear.

    Static text and the tile names are in the PNG. The timecode item is not.
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    # drawbox does not fill alpha on an already-transparent frame, so the bands are a geq.
    footer_top = frame.height - frame.footer_h if frame.footer_h else frame.height + 1
    parts = [
        "format=rgba",
        "geq=r='0':g='0':b='0':"
        f"a='if(lt(Y,{frame.header_h}),255,if(gte(Y,{footer_top}),255,0))'",
        "format=rgba",
    ]
    labels = [item for item in frame.labels if item.kind != "timecode"] + list(frame.tile_labels or [])
    with tempfile.TemporaryDirectory(prefix="mcsync_overlay_") as folder:
        folder_path = Path(folder)
        if font is not None:
            import multiview
            font_esc = multiview.escape_drawtext(str(font))
            for i, label in enumerate(labels):
                if not (label.text or "").strip():
                    continue
                text_path = folder_path / f"t{i}.txt"
                text_path.write_text(label.text, encoding="utf-8")
                color = multiview._fontcolor(label.color)
                box = ":box=1:boxcolor=black@0.55:boxborderw=6" if label.box else ""
                parts.append(
                    f"drawtext=fontfile={font_esc}:expansion=none:textfile={text_path}:"
                    f"fontsize={label.font_size}:fontcolor={color}{box}:x={label.x_expr}:y={label.y_expr}"
                )
        graph = ",".join(parts)
        cmd = [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-f", "lavfi", "-i", f"color=c=black@0.0:s={frame.width}x{frame.height}:d=1,format=rgba",
            "-vf", graph, "-frames:v", "1", "-pix_fmt", "rgba", str(path),
        ]
        try:
            subprocess.run(cmd, check=True, timeout=60)
        except subprocess.CalledProcessError as exc:
            raise ms.ToolError(f"Could not draw the preview overlay: ffmpeg exited {exc.returncode}")
        except subprocess.TimeoutExpired:
            raise ms.ToolError("Could not draw the preview overlay: ffmpeg timed out")
    if not path.is_file():
        raise ms.ToolError("The preview overlay was not written.")
    return path


def build_preview_fcpxml(plan: ms.Plan, name: str, frame: mvlayout.FrameLayout, *,
                         overlay: Path, bars=None, tc_start: str = "00:00:00:00") -> bytes:
    """One project whose picture matches ``frame`` and whose sync matches ``plan``."""
    if plan.duration_frames <= 0:
        raise ms.ToolError("Nothing to preview: the timeline has no frames.")
    fd = 1 / plan.fps
    total = plan.duration_frames
    ids = _Ids()
    root = ET.Element("fcpxml", version=ms.FCPXML_VERSION)
    res = ET.SubElement(root, "resources")
    seq_fmt = ids()
    ET.SubElement(res, "format", id=seq_fmt, name=f"FFVideoFormat{frame.width}x{frame.height}p{ms._rate_name(plan.fps)}",
                  frameDuration=ms.fmt_time(fd), width=str(frame.width), height=str(frame.height))
    formats = {}
    assets = {}

    def clip_format(clip: ms.Clip) -> str:
        w = clip.width or plan.width
        h = clip.height or plan.height
        fps = clip.fps or plan.fps
        key = (w, h, str(fps))
        if key not in formats:
            fid = ids()
            formats[key] = fid
            ET.SubElement(res, "format", id=fid, name=f"FFVideoFormat{h}p{ms._rate_name(fps)}",
                          frameDuration=ms.fmt_time(1 / fps), width=str(w), height=str(h))
        return formats[key]

    def add_asset(clip: ms.Clip) -> str:
        if id(clip) in assets:
            return assets[id(clip)]
        aid = ids()
        assets[id(clip)] = aid
        start = ms._asset_start(clip)
        fps = clip.fps or plan.fps
        n = max(1, int(round(clip.duration * float(fps)))) if clip.duration else max(1, clip.dur_frames or 1)
        attrs = dict(id=aid, name=clip.path.stem, src=clip.path.resolve().as_uri(), start=ms.fmt_time(start),
                     duration=ms.fmt_time(Fraction(n) / fps), hasVideo="1", format=clip_format(clip))
        if clip.has_audio:
            attrs.update(hasAudio="1", audioSources="1", audioChannels=str(max(1, clip.audio_channels or 2)))
            rate = {32000: "32k", 44100: "44.1k", 48000: "48k", 88200: "88.2k", 96000: "96k"}.get(clip.audio_rate)
            if rate:
                attrs["audioRate"] = rate
        ET.SubElement(res, "asset", **attrs)
        return aid

    bars_ref = None
    bars_fmt = seq_fmt
    if bars is not None and bars.mode == "generator":
        from bars import COLOR_BARS_UID
        bars_ref = ids()
        ET.SubElement(res, "effect", id=bars_ref, name="Color Bars", uid=COLOR_BARS_UID)
    elif bars is not None and bars.path:
        bars_fmt = ids()
        ET.SubElement(res, "format", id=bars_fmt, name=f"FFVideoFormat{plan.height}p{ms._rate_name(plan.fps)}",
                      frameDuration=ms.fmt_time(fd), width=str(plan.width), height=str(plan.height))
        bars_ref = ids()
        ET.SubElement(res, "asset", id=bars_ref, name="SMPTE Color Bars", src=Path(bars.path).resolve().as_uri(),
                      start="0s", duration=ms.fmt_time(bars.frames * fd), hasVideo="1", hasAudio="1",
                      audioSources="1", audioChannels="2", audioRate="48k", format=bars_fmt)

    overlay_id = ids()
    ET.SubElement(res, "asset", id=overlay_id, name="Multicam Preview Overlay", src=Path(overlay).resolve().as_uri(),
                  start="0s", duration=ms.fmt_time(total * fd), hasVideo="1", format=seq_fmt)
    title_id = ids("title")
    ET.SubElement(res, "effect", id=title_id, name="Basic Title", uid=BASIC_TITLE_UID)

    ref = next(a for a in plan.angles if a.number == plan.opts.ref)
    ref_slot = plan.angles.index(ref)
    lib = ET.SubElement(root, "library", location=ms.library_location(plan.root))
    event = ET.SubElement(lib, "event", name=name)
    project = ET.SubElement(event, "project", name=f"{name} Multicam-Preview")
    seq = ET.SubElement(project, "sequence", format=seq_fmt, duration=ms.fmt_time(total * fd), tcStart="0s",
                        tcFormat=ms._tcf(plan), audioLayout="stereo", audioRate="48k")
    ET.SubElement(seq, "note").text = (
        "Multicam-Preview. Tiles are scaled with adjust-transform. "
        "The title is a static timecode guide; the running counter is a Fusion title. "
        "See the sync report for Position X/Y, Size, and Start TC."
    )
    spine = ET.SubElement(seq, "spine")

    from bars import lane_spans, tile_gap
    pieces = []
    prim = lane_spans([c for c in ref.clips if c.status == "placed"], total)
    if not prim:
        prim = [type("S", (), {"start": 0, "dur": total, "clip": None})()]
    for span in prim:
        if span.clip is not None:
            el = _media_el(spine, span.clip, add_asset(span.clip), clip_format(span.clip), plan, span.start * fd, None,
                           frame, frame.tiles[ref_slot], mute=False)
            pieces.append((span.start, span.dur, el, ms._asset_start(span.clip)))
        elif bars is not None and bars_ref is not None:
            chunks = [(span.start, span.dur)] if bars.mode == "generator" else tile_gap(span.start, span.dur, bars.frames)
            for off, dur in chunks:
                el = _bars_el(spine, plan, bars_fmt, bars_ref, off * fd, dur * fd, None, frame, frame.tiles[ref_slot], bars)
                pieces.append((off, dur, el, Fraction(0)))
        else:
            el = ET.SubElement(spine, "gap", name="Gap", offset=ms.fmt_time(span.start * fd), start="0s",
                               duration=ms.fmt_time(span.dur * fd))
            pieces.append((span.start, span.dur, el, Fraction(0)))

    starts = [p[0] for p in pieces]
    import bisect
    top_lane = len(plan.angles) + 1
    title_lane = top_lane + 1
    style_n = 0
    for slot, angle in enumerate(plan.angles):
        if angle is ref:
            continue
        lane = slot + 1 if slot < ref_slot else slot
        rect = frame.tiles[slot]
        for span in lane_spans([c for c in angle.clips if c.status == "placed"], total):
            chunks = [(span.start, span.dur, span.clip)]
            if span.clip is None:
                if bars is None or bars_ref is None:
                    continue
                chunks = [(off, dur, None) for off, dur in (
                    [(span.start, span.dur)] if bars.mode == "generator" else tile_gap(span.start, span.dur, bars.frames)
                )]
            for off, dur, clip in chunks:
                parent = max(0, bisect.bisect_right(starts, off) - 1)
                parent_start, _parent_dur, parent_el, parent_media = pieces[parent]
                child_off = parent_media + (off - parent_start) * fd
                if clip is not None:
                    _media_el(parent_el, clip, add_asset(clip), clip_format(clip), plan, child_off, lane, frame, rect, mute=True)
                else:
                    _bars_el(parent_el, plan, bars_fmt, bars_ref, child_off, dur * fd, lane, frame, rect, bars)
    for parent_start, parent_dur, parent_el, parent_media in pieces:
        child_off = parent_media
        _overlay_el(parent_el, overlay_id, plan, child_off, parent_dur * fd, top_lane)
        style_n += 1
        _title_el(parent_el, title_id, f"ts{style_n}", plan, frame, tc_start, child_off, parent_dur * fd, title_lane)
    return ms._finish(root)


def _media_el(parent, clip, ref, seq_fmt, plan, offset, lane, frame, rect, mute: bool):
    attrs = dict(ref=ref, name=clip.path.stem, offset=ms.fmt_time(offset), start=ms.fmt_time(ms._asset_start(clip)),
                 duration=ms.fmt_time(clip.dur_frames * (1 / plan.fps)), format=seq_fmt, tcFormat=ms._tcf(plan))
    if lane:
        attrs["lane"] = str(lane)
    if mute:
        attrs["srcEnable"] = "video"
    el = ET.SubElement(parent, "asset-clip", **attrs)
    _transform(el, rect, frame, clip.width or plan.width, clip.height or plan.height)
    if mute:
        ET.SubElement(el, "adjust-volume", amount="-96dB")
    return el


def _bars_el(parent, plan, seq_fmt, ref, offset, duration, lane, frame, rect, bars):
    w = plan.width or frame.tile_w
    h = plan.height or frame.tile_h
    if bars.mode == "generator":
        attrs = dict(ref=ref, name="SMPTE Color Bars", offset=ms.fmt_time(offset), start="0s", duration=ms.fmt_time(duration))
        if lane:
            attrs["lane"] = str(lane)
        el = ET.SubElement(parent, "video", **attrs)
        _transform(el, rect, frame, w, h)
        return el
    attrs = dict(ref=ref, name="SMPTE Color Bars", offset=ms.fmt_time(offset), start="0s",
                 duration=ms.fmt_time(duration), format=seq_fmt, tcFormat=ms._tcf(plan), srcEnable="video")
    if lane:
        attrs["lane"] = str(lane)
    el = ET.SubElement(parent, "asset-clip", **attrs)
    _transform(el, rect, frame, w, h)
    ET.SubElement(el, "adjust-volume", amount="-96dB")
    return el


def _transform(el, rect, frame, clip_w, clip_h):
    pos_x, pos_y, scale_x, scale_y = tile_transform(rect, frame, clip_w, clip_h)
    ET.SubElement(el, "adjust-conform", type="fit")
    ET.SubElement(el, "adjust-transform", position=_pair(pos_x, pos_y), scale=_pair(scale_x, scale_y), anchor="0 0")


def _overlay_el(parent, ref, plan, offset, duration, lane):
    el = ET.SubElement(parent, "video", ref=ref, name="Multicam Preview Overlay", lane=str(lane),
                       offset=ms.fmt_time(offset), start="0s", duration=ms.fmt_time(duration))
    ET.SubElement(el, "adjust-conform", type="fit")
    return el


def _title_el(parent, ref, style_id, plan, frame, tc_start, offset, duration, lane):
    """A static title at the timecode item. It does not count; it marks the spot."""
    place_text = fusion_start_tc(plan, tc_start)
    label = next((item for item in frame.labels if item.kind == "timecode"), None)
    if label is not None and label.text:
        place_text = f"{label.text}{place_text}"
    # Center the guide on the timecode item without the Resolve fit division (a title is not a camera).
    text_w = max(1, int((label.font_size if label else 36) * 8))
    text_h = max(1, label.font_size if label else 36)
    if label is not None:
        x, y = mvlayout.anchor_xy(label.x_expr, label.y_expr, width=frame.width, text_w=text_w, text_h=text_h)
        cx, cy = x + text_w / 2.0, y + text_h / 2.0
    else:
        cx, cy = frame.width - frame.margin, max(1, frame.header_h) / 2.0
    pos_x = (cx - frame.width / 2.0) / frame.height * 100.0
    pos_y = (frame.height / 2.0 - cy) / frame.height * 100.0
    el = ET.SubElement(parent, "title", ref=ref, name="Timecode guide", lane=str(lane),
                       offset=ms.fmt_time(offset), start="0s", duration=ms.fmt_time(duration))
    text = ET.SubElement(el, "text")
    ET.SubElement(text, "text-style", ref=style_id).text = place_text
    style_def = ET.SubElement(el, "text-style-def", id=style_id)
    ET.SubElement(style_def, "text-style", font=(label.font_family if label else frame.font_family) or "Helvetica",
                  fontSize=str(label.font_size if label else 36), fontColor="1 1 1 1",
                  alignment=(label.align if label else "right"))
    ET.SubElement(el, "adjust-conform", type="fit")
    ET.SubElement(el, "adjust-transform", position=_pair(pos_x, pos_y), scale="1 1", anchor="0 0")
    return el


def write_preview(plan: ms.Plan, output: Path, *, bars=None, layout: Optional[mvlayout.LayoutSpec] = None,
                  tc_start: str = "00:00:00:00") -> Tuple[List[Path], str]:
    """Write the preview FCPXML and its overlay. Returns the files and the Fusion guide."""
    import multiview
    spec = layout or mvlayout.default_spec()
    names = [a.name for a in plan.angles]
    frame = mvlayout.compute_layout(len(plan.angles), spec, preview=False, folder_name=plan.root.name, angle_names=names)
    output = Path(output)
    png = output.with_name(output.stem + ".png")
    font, _note = multiview.resolve_font(spec.font_family)
    render_overlay(frame, png, font)
    output.write_bytes(build_preview_fcpxml(plan, output.stem.replace("_multicam_preview", "") or output.stem,
                                            frame, overlay=png, bars=bars, tc_start=tc_start))
    label = next((item for item in frame.labels if item.kind == "timecode"), None)
    sample = f"{label.text if label else ''}{tc_start or '00:00:00:00'}"
    if font is not None and label is not None:
        text_w, text_h = _measure(font, sample, label.font_size)
    else:
        text_w, text_h = (label.font_size * 8 if label else 200), (label.font_size if label else 36)
    return [output, png], guide_text(plan, frame, tc_start, text_w=text_w, text_h=text_h)
