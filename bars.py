"""SMPTE bars that fill the empty stretches of each angle lane.

Resolve 18.6 does not reliably import FCP's Color Bars generator, so the default
is a real movie: ffmpeg's smptehdbars, encoded as ProRes 422 Proxy (silent
stereo, no test tone) and reused from ``<output>/_multicam_sync/``. Each gap
is covered by one or more asset-clips of that file. They abut the real clips
and never overlap them.

``generator`` mode writes an FCPXML ``<video>`` that points at FCP's Color Bars
Motion template instead. Resolve may map that to its own generator, or it may
come in offline. It is marked experimental.
"""
from __future__ import annotations

import re
import subprocess
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import List, Optional, Sequence, Tuple

import multicam_sync as ms

# Apple's built-in Motion template. Resolve 18.6 may not translate it.
COLOR_BARS_UID = "~/Generators.localized/Elements.localized/Color Bars.localized/Color Bars.motn"

# About ten seconds. Long gaps repeat this file; we do not render a hours-long master.
BARS_TARGET_SECONDS = 10


@dataclass
class Span:
    """One contiguous piece of a lane. ``clip`` is None for a gap."""
    start: int
    dur: int
    clip: Optional[ms.Clip]


@dataclass
class BarsFill:
    """How empty frames of a lane are filled. ``frames`` is the media length of the clip mode file."""
    mode: str = "clip"                 # clip | generator
    path: Optional[Path] = None
    frames: int = 0


def bars_clip_name(index: int, folder_name: str) -> str:
    """'BARS - 04 GH2 Left' from angle 4 and a folder that may already start with that number."""
    rest = re.sub(r"^\s*\d+\s*", "", folder_name or "").strip() or (folder_name or "angle")
    return f"BARS - {index:02d} {rest}"


def bars_filename(height: int, fps: Fraction) -> str:
    """SMPTE_bars_1080p23976.mov and the same idea for other sizes and rates."""
    rate = {
        Fraction(24000, 1001): "23976",
        Fraction(30000, 1001): "2997",
        Fraction(60000, 1001): "5994",
    }.get(fps)
    if rate is None:
        rate = str(int(fps)) if fps.denominator == 1 else f"{float(fps):.3f}".rstrip("0").rstrip(".").replace(".", "")
    return f"SMPTE_bars_{height}p{rate}.mov"


def bars_frame_count(fps: Fraction) -> int:
    """Exact frame count of the cached bars movie, about ten seconds at this rate."""
    return max(1, int(round(BARS_TARGET_SECONDS * float(fps))))


def lane_spans(clips: Sequence[ms.Clip], total: int) -> List[Span]:
    """Placed clips plus the gaps before the first, between clips, and after the last.

    The pieces abut, do not overlap, and together cover ``[0, total)``. Clips that
    still overlap after finalize are clipped to the free region rather than drawn
    on top of a neighbour.
    """
    if total < 0:
        raise ms.ToolError("timeline length is negative")
    placed = sorted(
        (c for c in clips if getattr(c, "status", "") == "placed" and c.offset_frames is not None and (c.dur_frames or 0) > 0),
        key=lambda c: (int(c.offset_frames), c.path.name),
    )
    spans: List[Span] = []
    cur = 0
    for c in placed:
        start = max(int(c.offset_frames), cur)
        end = int(c.offset_frames) + int(c.dur_frames)
        if start > cur:
            spans.append(Span(cur, start - cur, None))
        if end > start:
            spans.append(Span(start, end - start, c))
            cur = end
    if cur < total:
        spans.append(Span(cur, total - cur, None))
    elif cur > total and spans:
        # The last clip was trimmed in finalize to the timeline; don't run past it.
        over = cur - total
        last = spans[-1]
        if last.clip is not None and last.dur > over:
            spans[-1] = Span(last.start, last.dur - over, last.clip)
    return [s for s in spans if s.dur > 0]


def tile_gap(start: int, dur: int, media_frames: int) -> List[Tuple[int, int]]:
    """Split one gap into abutting pieces no longer than the bars media."""
    if dur <= 0:
        return []
    if media_frames <= 0:
        raise ms.ToolError("SMPTE bars media has no frames")
    out: List[Tuple[int, int]] = []
    left = dur
    off = start
    while left > 0:
        take = min(left, media_frames)
        out.append((off, take))
        off += take
        left -= take
    return out


def _encoders() -> str:
    r = subprocess.run(["ffmpeg", "-hide_banner", "-encoders"], capture_output=True, text=True)
    return r.stdout or ""


def bars_video_args(encoders: Optional[str] = None) -> List[str]:
    """ProRes 422 Proxy when ffmpeg has prores_ks, otherwise DNxHR LB.

    Both are intraframe codecs Resolve 18.6 on Monterey decodes without a plugin.
    Proxy/LB keeps a ten-second master small.
    """
    text = _encoders() if encoders is None else encoders
    if "prores_ks" in text:
        return ["-c:v", "prores_ks", "-profile:v", "0", "-pix_fmt", "yuv422p10le"]
    if re.search(r"\bdnxhd\b", text):
        return ["-c:v", "dnxhd", "-profile:v", "dnxhr_lb", "-pix_fmt", "yuv422p"]
    raise ms.ToolError(
        "ffmpeg cannot write SMPTE bars: need the prores_ks encoder (ProRes 422 Proxy) or dnxhd (DNxHR LB).")


def ensure_bars_media(directory: Path, width: int, height: int, fps: Fraction) -> Tuple[Path, int]:
    """Create or reuse the bars movie for this frame size and rate. Returns (path, frame count).

    The file is silent stereo, not the SMPTE tone, so a gap does not blast a 1 kHz beep into the
    multicam. An audio stream is still there, which keeps the angle's audio patch from going empty
    on the bars stretches. Video is ProRes 422 Proxy when the encoder exists.
    """
    if width < 2 or height < 2:
        raise ms.ToolError(f"cannot make SMPTE bars at {width}x{height}")
    width -= width % 2
    height -= height % 2
    frames = bars_frame_count(fps)
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / bars_filename(height, fps)
    if path.is_file() and path.stat().st_size > 0 and _bars_match(path, width, height, frames):
        return path, frames
    dur = frames / float(fps)
    rate = f"{fps.numerator}/{fps.denominator}"
    cmd = [
        "ffmpeg", "-y", "-nostdin", "-hide_banner",
        "-f", "lavfi", "-i", f"smptehdbars=size={width}x{height}:rate={rate}:d={dur:.6f}",
        "-f", "lavfi", "-i", f"anullsrc=channel_layout=stereo:sample_rate=48000:d={dur:.6f}",
        "-frames:v", str(frames),
        *bars_video_args(),
        "-c:a", "pcm_s16le",
        str(path),
    ]
    proc = subprocess.run(cmd, capture_output=True)
    if proc.returncode != 0 or not path.is_file():
        tail = proc.stderr.decode("utf-8", "replace").strip().splitlines()
        raise ms.ToolError(f"could not write SMPTE bars: {tail[-1] if tail else 'ffmpeg failed'}")
    return path, frames


def _bars_match(path: Path, width: int, height: int, frames: int) -> bool:
    """True when an existing file is already the right picture size and at least as long as we need."""
    try:
        r = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=width,height,nb_frames",
             "-of", "default=nw=1", str(path)],
            capture_output=True, text=True, timeout=20,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    if r.returncode != 0:
        return False
    info = {}
    for line in r.stdout.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            info[k] = v
    try:
        ok_size = int(info.get("width", 0)) == width and int(info.get("height", 0)) == height
        got = int(info.get("nb_frames") or 0)
    except ValueError:
        return False
    return ok_size and got >= frames
