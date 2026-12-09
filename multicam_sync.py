#!/usr/bin/env python3
"""multicam_sync: sync numbered camera folders by audio and write an FCPXML 1.8 timeline for DaVinci Resolve.

Input : a parent folder holding numbered angle folders ("1 Q2n Left", "2 Center", ...).  The leading number is the
        angle number in the multicam: reading order across the multicam viewer grid (1 top-left, 2 top-middle, ...).
Sync  : every clip of every other angle is placed on the reference angle's timeline by audio cross-correlation
        (ffmpeg -> mono 4 kHz -> numpy FFT, GCC-PHAT, block-wise so 1 h+ clips stay cheap in memory).
Output: <name>.fcpxml (one video lane per angle; angle 1 on V1), <name>_sync_report.csv / .txt, and optionally a
        direct multicam clip and a Multicam-Preview timeline.  Source media is only ever read.

Requires Python 3.10+, numpy, and ffmpeg + ffprobe on PATH.  See README.md / QUICKSTART.md.
"""
from __future__ import annotations

import argparse
import bisect
import csv
import hashlib
import inspect
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from fractions import Fraction
from pathlib import Path
from typing import Dict, List, Optional, Tuple

try:
    import numpy as np
except ImportError:  # pragma: no cover
    sys.exit("ERROR: numpy is required.  Install it with:  python3 -m pip install numpy")

__version__ = "0.6.0"

VIDEO_EXTS = {".mp4", ".mov", ".m4v", ".mts", ".m2ts", ".mxf", ".mkv", ".avi", ".mpg", ".mpeg", ".mpeg4", ".ts"}
MAX_RESOLVE_ANGLES = 16
FPS_CHOICES = [Fraction(24000, 1001), Fraction(24), Fraction(25), Fraction(30000, 1001), Fraction(30),
               Fraction(50), Fraction(60000, 1001), Fraction(60)]
FCPXML_VERSION = "1.8"


class ToolError(Exception):
    """A problem the user can fix; printed without a traceback."""


class Cancelled(Exception):
    """The caller asked the run to stop (GUI Cancel). Not a user-input error."""


def log(msg: str = "") -> None:
    print(msg, file=sys.stderr, flush=True)


def _accepts_fraction(callback) -> bool:
    """True when `callback(message, fraction)` is safe. The CLI logger and the old
    one-argument progress hooks stay one-argument, so they print the same lines as before."""
    try:
        params = list(inspect.signature(callback).parameters.values())
    except (TypeError, ValueError):
        return False
    positional = [p for p in params if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)]
    return len(positional) >= 2 or any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in params)


def _emit_progress(callback, message: str, fraction: Optional[float] = None) -> None:
    """Report a progress line. A fraction is passed only to callbacks that accept it,
    so the CLI's stderr text does not change."""
    if callback is None:
        return
    if fraction is not None and _accepts_fraction(callback):
        callback(message, fraction)
    else:
        callback(message)


def _emit_fraction(callback, message: str, fraction: float) -> None:
    """A bar update that the CLI logger never sees (it only accepts one argument)."""
    if callback is not None and _accepts_fraction(callback):
        callback(message, fraction)


def _cancelled(cancel) -> bool:
    """`cancel` is a threading.Event (has is_set) or a zero-arg callable."""
    if cancel is None:
        return False
    is_set = getattr(cancel, "is_set", None)
    if callable(is_set):
        return bool(is_set())
    return bool(cancel())


# ============================================================================ small helpers

def natural_key(s: str):
    """Natural sort: 'clip2' < 'clip10'."""
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", s)]


def snap_fps(value: float) -> Fraction:
    """Snap a measured frame rate to the nearest standard rate (29.97 -> 30000/1001, ...)."""
    for f in FPS_CHOICES:
        if abs(value - float(f)) < 0.02:
            return f
    return Fraction(round(value * 1000), 1000).limit_denominator(1001)


def parse_fps_arg(text: str) -> Fraction:
    t = text.strip()
    if "/" in t:
        n, d = t.split("/", 1)
        return Fraction(int(n), int(d))
    try:
        return snap_fps(float(t))
    except ValueError:
        raise ToolError(f"--fps: cannot read {text!r}; use e.g. 29.97, 25 or 30000/1001")


def fps_label(f: Fraction) -> str:
    return f"{float(f):.3f}".rstrip("0").rstrip(".")


def fmt_time(sec: Fraction) -> str:
    """FCPXML rational time: '5s' or '1001/30000s'."""
    sec = Fraction(sec)
    return f"{sec.numerator}s" if sec.denominator == 1 else f"{sec.numerator}/{sec.denominator}s"


def tc_to_frames(tc: str, fps: Fraction, drop: bool) -> int:
    """'HH:MM:SS:FF' (or ';' before FF for drop frame) -> frame count."""
    h, m, s, f = (int(x) for x in re.split(r"[:;.]", tc.strip()))
    nominal = int(round(float(fps)))
    total = ((h * 60 + m) * 60 + s) * nominal + f
    if drop and nominal in (30, 60):
        dropn = 2 if nominal == 30 else 4
        total_minutes = h * 60 + m
        total -= dropn * (total_minutes - total_minutes // 10)
    return total


def grid_cols(n: int) -> int:
    """Resolve's multicam viewer: 3x3 up to 9 angles, 4x4 for 10-16 (it picks the grid itself)."""
    return 3 if n <= 9 else 4


def grid_text(angles: List[Tuple[int, str]]) -> str:
    """Draw the grid the multicam viewer should show. `angles` = [(folder number, folder name)] in angle order."""
    n = len(angles)
    cols = grid_cols(n)
    rows = math.ceil(n / cols)
    cells = [f"{i + 1}: {name}" + ("" if num == i + 1 else f" (folder {num})") for i, (num, name) in enumerate(angles)]
    width = min(max(len(c) for c in cells) + 2, 34)
    lines = [f"Expected multicam viewer layout: {cols}x{cols} grid, reading order, {n} angle{'s' if n != 1 else ''}"
             f" ({rows} row{'s' if rows != 1 else ''} used)"]
    for r in range(rows):
        row = cells[r * cols:(r + 1) * cols]
        lines.append("  " + " ".join(("[" + c[:width - 2]).ljust(width - 1) + "]" for c in row))
    return "\n".join(lines)


# ============================================================================ data model

@dataclass
class Clip:
    angle: int                      # folder number
    folder: Path
    path: Path
    index: int = 0                  # position in the angle's natural-sorted clip list
    # --- from ffprobe
    error: Optional[str] = None
    fps: Optional[Fraction] = None
    width: int = 0
    height: int = 0
    duration: float = 0.0           # seconds
    has_audio: bool = False
    audio_channels: int = 0
    audio_rate: int = 0
    audio_lead: float = 0.0         # audio start_time minus video start_time (s)
    tc_frames: Optional[int] = None
    tc_text: Optional[str] = None
    tc_drop: bool = False
    creation: Optional[float] = None  # epoch seconds
    # --- analysis
    audio: Optional[np.ndarray] = None   # mono int16 at the analysis rate
    silent: bool = False
    # --- result
    status: str = "pending"         # placed | flagged | skipped
    position: Optional[float] = None     # seconds on the reference timeline (reference first clip = 0)
    psr: Optional[float] = None
    method: str = ""
    probes_ok: int = 0
    probes_total: int = 0
    drift_ms: Optional[float] = None
    notes: List[str] = field(default_factory=list)
    best_psr: Optional[float] = None     # best score seen even when flagged
    low_conf: bool = False
    reason: str = ""                    # why a flagged clip was left out
    agree_votes: list = field(default_factory=list)
    offset_frames: Optional[int] = None  # final, on the output timeline
    dur_frames: Optional[int] = None

    @property
    def rel(self) -> str:
        return f"{self.folder.name}/{self.path.name}"


@dataclass
class Angle:
    number: int
    folder: Path
    clips: List[Clip]

    @property
    def name(self) -> str:
        return self.folder.name


# ============================================================================ environment checks

def require_tools() -> None:
    missing = [t for t in ("ffmpeg", "ffprobe") if shutil.which(t) is None]
    if missing:
        raise ToolError(
            f"{' and '.join(missing)} not found on PATH.\n"
            "  macOS:  brew install ffmpeg      (or download static builds from https://evermeet.cx/ffmpeg/ and put "
            "ffmpeg + ffprobe in /usr/local/bin)\n"
            "  Linux:  sudo apt install ffmpeg  /  sudo dnf install ffmpeg  /  sudo pacman -S ffmpeg\n"
            "  Then check with:  ffmpeg -version")


# ============================================================================ folder discovery

def discover_angles(root: Path) -> Tuple[List[Angle], List[str]]:
    """Find numbered angle folders under `root`. Returns (angles sorted by number, warnings)."""
    warnings: List[str] = []
    if not root.exists():
        raise ToolError(f"Folder not found: {root}")
    if not root.is_dir():
        raise ToolError(f"Not a folder: {root}  (give the PARENT folder that contains the numbered angle folders)")
    numbered: Dict[int, List[Path]] = {}
    for d in sorted((p for p in root.iterdir() if p.is_dir() and not p.name.startswith(".")),
                    key=lambda p: natural_key(p.name)):
        m = re.match(r"^\s*(\d+)(?!\d)", d.name)
        if not m:
            warnings.append(f"ignoring folder without a leading number: {d.name!r}")
            continue
        numbered.setdefault(int(m.group(1)), []).append(d)
    dup = {n: ds for n, ds in numbered.items() if len(ds) > 1}
    if dup:
        raise ToolError("Duplicate angle numbers (each number may be used by one folder only):\n" + "\n".join(
            f"  {n}: " + ", ".join(repr(d.name) for d in ds) for n, ds in sorted(dup.items())))
    if not numbered:
        subs = [p.name for p in root.iterdir() if p.is_dir()]
        raise ToolError(f"No numbered angle folders found in {root}.\n"
                        "  Folders must start with a number, e.g. '1 Q2n Left', '2 Center', '3 Q2n Right'.\n"
                        f"  Sub-folders found: {subs if subs else 'none'}"
                        + ("\n  Hint: did you point at a single angle folder instead of its parent?"
                           if any(p.suffix.lower() in VIDEO_EXTS for p in root.iterdir()) else ""))
    angles = []
    for n in sorted(numbered):
        folder = numbered[n][0]
        files = sorted((f for f in folder.iterdir()
                        if f.is_file() and not f.name.startswith(".") and f.suffix.lower() in VIDEO_EXTS),
                       key=lambda f: natural_key(f.name))
        clips = [Clip(angle=n, folder=folder, path=f, index=i) for i, f in enumerate(files)]
        if not clips:
            warnings.append(f"angle {n} ({folder.name!r}) has no video files; it will be an empty lane")
        angles.append(Angle(n, folder, clips))
    if len(angles) > MAX_RESOLVE_ANGLES:
        warnings.append(f"{len(angles)} angles: Resolve's multicam viewer shows at most {MAX_RESOLVE_ANGLES} (4x4). "
                        "Extra angles may not be usable.")
    nums = [a.number for a in angles]
    if nums != list(range(1, len(nums) + 1)):
        warnings.append(
            f"folder numbers {nums} are not 1..{len(nums)}. Resolve numbers angles by position, so the angles become "
            + ", ".join(f"folder {n} -> angle {i + 1}" for i, n in enumerate(nums) if n != i + 1)
            + ". Rename the folders if you need exact grid cells.")
    return angles, warnings


# ============================================================================ ffprobe / audio extraction

def probe_clip(clip: Clip) -> None:
    """Fill the Clip's media fields from ffprobe. Sets clip.error if the file is unusable."""
    cmd = ["ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", str(clip.path)]
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, check=True).stdout
        info = json.loads(out)
    except subprocess.CalledProcessError as exc:
        clip.error = f"ffprobe could not read the file: {exc.stderr.strip().splitlines()[-1] if exc.stderr.strip() else 'unknown error'}"
        return
    except (json.JSONDecodeError, OSError) as exc:
        clip.error = f"ffprobe failed: {exc}"
        return
    streams = info.get("streams", [])
    v = next((s for s in streams if s.get("codec_type") == "video" and not s.get("disposition", {}).get("attached_pic")), None)
    a = next((s for s in streams if s.get("codec_type") == "audio"), None)
    fmt = info.get("format", {})
    if v is None:
        clip.error = "no video stream (audio-only files are not placed)"
        return

    def rate(s: str) -> float:
        try:
            n, d = s.split("/")
            return float(n) / float(d) if float(d) else 0.0
        except (ValueError, AttributeError):
            return 0.0

    r = rate(v.get("avg_frame_rate", "")) or rate(v.get("r_frame_rate", ""))
    if r <= 0:
        clip.error = "cannot determine the frame rate"
        return
    clip.fps = snap_fps(r)
    clip.width, clip.height = int(v.get("width", 0)), int(v.get("height", 0))
    dur = v.get("duration") or fmt.get("duration")
    try:
        clip.duration = float(dur)
    except (TypeError, ValueError):
        clip.error = "cannot determine the duration"
        return
    if a is not None:
        clip.has_audio = True
        clip.audio_channels = int(a.get("channels", 2) or 2)
        clip.audio_rate = int(a.get("sample_rate", 48000) or 48000)
        try:
            clip.audio_lead = float(a.get("start_time", 0)) - float(v.get("start_time", 0))
            if abs(clip.audio_lead) > 5:  # implausible; ignore
                clip.audio_lead = 0.0
        except (TypeError, ValueError):
            clip.audio_lead = 0.0
    # timecode: any stream or the container
    tc = None
    for tags in [s.get("tags", {}) for s in streams] + [fmt.get("tags", {})]:
        for k, val in tags.items():
            if k.lower() == "timecode" and re.match(r"^\d+[:;]\d+[:;]\d+[:;.]\d+$", str(val).strip()):
                tc = str(val).strip()
                break
        if tc:
            break
    if tc:
        clip.tc_text = tc
        clip.tc_drop = ";" in tc
        clip.tc_frames = tc_to_frames(tc, clip.fps, clip.tc_drop)
    ct = fmt.get("tags", {}).get("creation_time") or v.get("tags", {}).get("creation_time")
    if ct:
        try:
            from datetime import datetime, timezone
            s = ct.replace("Z", "+00:00")
            dt = datetime.fromisoformat(s)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            clip.creation = dt.timestamp()
        except ValueError:
            pass


def _cache_path(cache_dir: Optional[Path], clip: Clip, rate: int) -> Optional[Path]:
    if cache_dir is None:
        return None
    st = clip.path.stat()
    key = hashlib.sha1(f"{clip.path.resolve()}|{st.st_size}|{st.st_mtime_ns}|{rate}".encode("utf-8")).hexdigest()
    return cache_dir / f"{key}.npy"


def extract_audio(clip: Clip, rate: int, cache_dir: Optional[Path], cancel=None) -> np.ndarray:
    """Decode the first audio stream to mono int16 at `rate` (ffmpeg does the downmix and resample, so a 1 h clip
    is ~29 MB at 4 kHz; the full-rate audio is never held in Python).

    With no cancel callback the decode is one blocking ffmpeg call, same as before. With one, the process is
    polled so Cancel can kill a long extract."""
    cp = _cache_path(cache_dir, clip, rate)
    if cp is not None and cp.exists():
        try:
            return np.load(cp)
        except (OSError, ValueError):
            pass
    if _cancelled(cancel):
        raise Cancelled("Cancelled.")
    cmd = ["ffmpeg", "-nostdin", "-v", "error", "-i", str(clip.path), "-map", "0:a:0", "-vn", "-sn", "-dn",
           "-ac", "1", "-ar", str(rate), "-f", "s16le", "-"]
    if cancel is None:
        proc = subprocess.run(cmd, capture_output=True)
        if proc.returncode != 0 or not proc.stdout:
            msg = proc.stderr.decode("utf-8", "replace").strip().splitlines()
            raise ToolError(f"ffmpeg could not decode audio from {clip.path.name}: {msg[-1] if msg else 'no audio output'}")
        raw = proc.stdout
    else:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        while True:
            try:
                raw, err = proc.communicate(timeout=0.2)
                break
            except subprocess.TimeoutExpired:
                if _cancelled(cancel):
                    proc.kill()
                    proc.communicate()
                    raise Cancelled("Cancelled.")
        if proc.returncode != 0 or not raw:
            msg = err.decode("utf-8", "replace").strip().splitlines()
            raise ToolError(f"ffmpeg could not decode audio from {clip.path.name}: {msg[-1] if msg else 'no audio output'}")
    arr = np.frombuffer(raw, dtype="<i2")
    if cp is not None:
        try:
            cache_dir.mkdir(parents=True, exist_ok=True)
            tmp = cp.with_suffix(".tmp.npy")
            np.save(tmp, arr)
            os.replace(tmp, cp)
        except OSError:
            pass
    return arr


# ============================================================================ correlation engine

@dataclass
class Probe:
    """A short slice of one target clip's audio, correlated against reference audio."""
    clip: Clip
    q: int                      # start sample of the slice inside clip.audio
    length: int
    kind: str = "full"          # full | verify | bounded
    spec: Optional[np.ndarray] = None            # whitened, conjugated spectrum (complex64), built lazily
    # reference index -> up to `npeaks` (PSR, lag samples), best first
    results: Dict[int, List[Tuple[float, float]]] = field(default_factory=dict)
    best_psr: float = 0.0       # best score seen for this probe against anything (for the debug output)
    group: int = -1             # slices of one clip that overlap by more than 25 % share a group: they are not independent evidence


def _whiten(spec: np.ndarray, rate: int, nfft: int) -> np.ndarray:
    """GCC-PHAT weighting inside 100 Hz .. 0.45*rate: unit magnitude per bin (with a small floor)."""
    lo, hi = int(100 * nfft / rate), int(0.45 * nfft)
    out = np.zeros(spec.shape, dtype=np.complex64)
    band = spec[lo:hi]
    mag = np.abs(band)
    eps = 0.02 * float(mag.mean()) + 1e-9
    out[lo:hi] = band / (mag + eps)
    return out


def assign_groups(probes: List[Probe]) -> None:
    """Greedy: slices (sorted by start) that begin less than 0.75 slice-lengths after the group's first slice share a group."""
    gid, gstart = 0, None
    for p in sorted(probes, key=lambda p: p.q):
        if gstart is None or p.q - gstart >= 0.75 * p.length:
            gid += 1
            gstart = p.q
        p.group = gid


def make_probes(clip: Clip, rate: int, probe_s: float, count: int = 3, kind: str = "full") -> List[Probe]:
    """Slices of the target clip: the whole clip if it is short, else `count` slices spread evenly from the start to
    the end (always including both ends)."""
    a = clip.audio
    n = len(a)
    p = int(probe_s * rate)
    if n <= int(1.25 * p):
        starts, length = [0], n
    else:
        length = p
        starts = sorted({int(x) for x in np.linspace(0, n - p, max(2, count))})
    probes = []
    for s in starts:
        seg = a[s:s + length]
        if float(np.sqrt(np.mean(seg.astype(np.float64) ** 2))) < 2.0:   # digital silence: useless
            continue
        probes.append(Probe(clip, s, len(seg), kind))
    assign_groups(probes)
    return probes


def threshold_for(n_lags: float, base: float) -> float:
    """Smaller search spaces need a lower PSR for the same false-alarm rate: the largest of M noise samples is about
    sqrt(2 ln M) sigma, so accept that plus a margin (real audio has heavier tails than Gaussian noise, hence the
    margin and the floor of 7), but never more than the user's --min-psr."""
    return min(base, max(7.0, math.sqrt(2.0 * math.log(max(n_lags, 10.0))) + 3.0))


def correlate(refs: List[np.ndarray], probes: List[Probe], rate: int, min_overlap_s: float, progress=None,
              npeaks: int = 3, cancel=None) -> None:
    """Block-wise (overlap-save) GCC-PHAT of every probe against every reference array.
    Fills probe.results[ref index] = [(PSR, lag), ...] (up to `npeaks` separate peaks, best first) where lag is the
    sample of the reference that the probe's first sample lines up with (negative = starts before the reference).
    Memory: a few FFT blocks plus the whitened probe spectra; independent of the reference length."""
    if not probes:
        return
    pmax = max(p.length for p in probes)
    nfft = 1 << max(16, math.ceil(math.log2(3 * pmax)))
    stride = nfft - pmax + 1
    W = max(8, int(0.25 * rate))            # peaks must be 2W+1 samples apart; the +-W around each is excluded from noise stats
    for pr in probes:
        seg = pr.clip.audio[pr.q:pr.q + pr.length].astype(np.float32)
        seg -= seg.mean()
        pr.spec = np.conj(_whiten(np.fft.rfft(seg, nfft), rate, nfft))
        pr.results = {}
    mo = {id(pr): min(int(min_overlap_s * rate), pr.length) for pr in probes}
    for j, ref in enumerate(refs):
        lr = len(ref)
        st = {id(pr): dict(n=0, s=0.0, ss=0.0, peaks=[]) for pr in probes}
        # allowed p' (p' = lag + pmax - 1) range per probe
        bounds = {id(pr): (pmax - 1 - pr.length + mo[id(pr)], lr + pmax - 1 - mo[id(pr)]) for pr in probes}
        if all(b[1] < b[0] for b in bounds.values()):
            continue
        last = lr + pmax - 2
        t0 = time.time()
        for s0 in range(0, last + 1, stride):
            if _cancelled(cancel):
                raise Cancelled("Cancelled.")
            active = [pr for pr in probes if bounds[id(pr)][1] >= bounds[id(pr)][0]
                      and max(bounds[id(pr)][0], s0) < min(bounds[id(pr)][1] + 1, s0 + stride)]
            if not active:
                continue
            win = np.zeros(nfft, dtype=np.float32)
            a0 = s0 - (pmax - 1)                       # reference sample index of window[0]
            lo_i, hi_i = max(a0, 0), min(a0 + nfft, lr)
            if hi_i > lo_i:
                win[lo_i - a0:hi_i - a0] = ref[lo_i:hi_i]
                win[lo_i - a0:hi_i - a0] -= win[lo_i - a0:hi_i - a0].mean()
            wf = _whiten(np.fft.rfft(win), rate, nfft)
            for pr in active:
                lo, hi = bounds[id(pr)]
                a, b = max(lo, s0), min(hi + 1, s0 + stride)
                out = np.fft.irfft(wf * pr.spec, nfft)
                seg = out[a - s0:b - s0].astype(np.float32, copy=False)
                d = st[id(pr)]
                seg64 = seg.astype(np.float64)
                d["n"] += len(seg)
                d["s"] += float(seg64.sum())
                d["ss"] += float(np.dot(seg64, seg64))
                work = seg.copy()
                new = []
                for _ in range(npeaks):                 # strongest peaks of this block, 2W apart
                    k = int(np.argmax(work))
                    v = float(work[k])
                    if not np.isfinite(v) or v <= 0:
                        break
                    wl, wh = max(0, k - W), min(len(seg), k + W + 1)
                    new.append((v, a + k, seg64[wl:wh].copy(), k - wl))
                    work[max(0, k - 2 * W):min(len(seg), k + 2 * W + 1)] = -np.inf
                kept: list = []
                for pk in sorted(d["peaks"] + new, key=lambda t: -t[0]):
                    if all(abs(pk[1] - q[1]) > 2 * W for q in kept):
                        kept.append(pk)
                    if len(kept) == npeaks:
                        break
                d["peaks"] = kept
        for pr in probes:
            d = st[id(pr)]
            if not d["peaks"]:
                continue
            n_rest = d["n"] - sum(len(p[2]) for p in d["peaks"])
            if n_rest < 100:
                continue
            mean = (d["s"] - sum(float(p[2].sum()) for p in d["peaks"])) / n_rest
            var = (d["ss"] - sum(float(np.dot(p[2], p[2])) for p in d["peaks"])) / n_rest - mean * mean
            sd = math.sqrt(max(var, 1e-30))
            res = []
            for v, loc, w, kk in d["peaks"]:
                psr = (v - mean) / sd
                delta = 0.0
                if 0 < kk < len(w) - 1:   # parabolic sub-sample interpolation
                    y0, y1, y2 = w[kk - 1], w[kk], w[kk + 1]
                    den = y0 - 2 * y1 + y2
                    if den < 0:
                        delta = float(np.clip(0.5 * (y0 - y2) / den, -1, 1))
                res.append((psr, loc + delta - (pmax - 1)))
            res.sort(reverse=True)
            pr.results[j] = res
            pr.best_psr = max(pr.best_psr, res[0][0])
        if progress:
            progress(j, time.time() - t0)


# ============================================================================ votes, clusters, reference signal

@dataclass
class Vote:
    """One probe peak: 'the clip would start at x on the timeline'."""
    clip: Clip
    probe: Probe
    j: int                 # reference clip index the peak was found in (-1 for window searches)
    psr: float
    delta: float           # clip start in that reference clip's own time (seconds); for window searches: x itself
    kind: str = "full"
    x_fixed: Optional[float] = None


@dataclass
class Hyp:
    x: float
    support: int
    score: float
    votes: List[Vote]      # best vote per supporting probe


def cluster_votes(items: List[Tuple[float, Vote]], tol: float, maxn: int = 3) -> List[Hyp]:
    """Group votes whose implied clip starts agree within `tol` seconds. A hypothesis is ranked by how many different
    probes support it, then by the sum of their best PSRs, so spurious single peaks cannot outvote a consistent set."""
    rest = sorted(items, key=lambda t: t[0])
    out: List[Hyp] = []
    while rest and len(out) < maxn:
        xs = [t[0] for t in rest]
        best = None
        for i in range(len(rest)):
            j = i
            while j < len(rest) and xs[j] - xs[i] <= tol:
                j += 1
            per_probe: Dict[int, Tuple[float, float, Vote]] = {}
            for x, v in rest[i:j]:
                key_ = v.probe.group if v.probe.group >= 0 else id(v.probe)
                cur = per_probe.get(key_)
                if cur is None or v.psr > cur[0]:
                    per_probe[key_] = (v.psr, x, v)
            key = (len(per_probe), sum(p[0] for p in per_probe.values()))
            if best is None or key > best[0]:
                best = (key, i, j, per_probe)
        _, i, j, per_probe = best
        votes = [p[2] for p in per_probe.values()]
        xs_h = np.array([p[1] for p in per_probe.values()])
        w = np.array([p[0] for p in per_probe.values()])
        order = np.argsort(xs_h)
        cw = np.cumsum(w[order])
        x = float(xs_h[order][int(np.searchsorted(cw, cw[-1] / 2))])       # weighted median
        out.append(Hyp(x, len(per_probe), float(w.sum()), votes))
        rest = rest[:i] + rest[j:]
    return out


class RefSignal:
    """The reference angle as one timeline of audio: each reference clip's audio laid at its current position
    (zeros where the reference recorder was off). Used for narrow window searches and coverage checks."""

    def __init__(self, ref_clips: List[Clip], ref_pos: List[float], rate: int):
        self.rate = rate
        self.items = []     # (start sample, array)
        for c, p in zip(ref_clips, ref_pos):
            if c.audio is not None and not c.silent:
                self.items.append((int(round((p + c.audio_lead) * rate)), c.audio))
        self.t_min = min((s for s, _ in self.items), default=0) / rate
        self.t_max = max((s + len(a) for s, a in self.items), default=0) / rate

    def segment(self, g0: float, g1: float) -> Tuple[np.ndarray, float, float]:
        """(int16 samples, covered fraction, exact start time) for audio-timeline seconds [g0, g1)."""
        i0 = int(round(g0 * self.rate))
        n = max(1, int(round(g1 * self.rate)) - i0)
        out = np.zeros(n, dtype=np.int16)
        covered = 0
        for s, a in self.items:
            lo, hi = max(s, i0), min(s + len(a), i0 + n)
            if hi > lo:
                out[lo - i0:hi - i0] = a[lo - s:hi - s]
                covered += hi - lo
        return out, min(1.0, covered / n), i0 / self.rate

    def coverage(self, g0: float, g1: float) -> float:
        i0, i1 = int(round(g0 * self.rate)), int(round(g1 * self.rate))
        n = max(1, i1 - i0)
        covered = sum(max(0, min(s + len(a), i1) - max(s, i0)) for s, a in self.items)
        return min(1.0, covered / n)


# ============================================================================ options, plan, overrides

@dataclass
class Options:
    ref: int
    fps: Optional[Fraction] = None
    rate: int = 4000
    probe_s: float = 30.0
    probe_spacing_s: float = 300.0    # extra verification slices along long clips
    min_psr: float = 8.0
    low_conf_psr: float = 12.0        # placed but marked low confidence below this (or with a single supporting slice)
    min_overlap_s: float = 3.0
    ref_placement: str = "auto"       # auto | timecode | creation | sequential
    overrides: Optional[Path] = None
    cache_dir: Optional[Path] = None
    jobs: int = 4
    reverse_lanes: bool = False
    order_check: bool = True          # clips of one camera must be in file-name order without overlaps
    debug: bool = False


@dataclass
class Plan:
    root: Path
    angles: List[Angle]
    opts: Options
    fps: Fraction
    width: int
    height: int
    drop: bool
    ref_method: str
    warnings: List[str]
    duration_frames: int = 0
    debug: List[str] = field(default_factory=list)

    @property
    def clips(self) -> List[Clip]:
        return [c for a in self.angles for c in a.clips]

    def placed(self) -> List[Clip]:
        return [c for c in self.clips if c.status == "placed"]


def load_overrides(path: Path) -> Dict[str, dict]:
    """JSON {"folder/file.mp4": 12.5 | {"position": 12.5} | {"exclude": true}} or CSV with columns file,position_s,exclude."""
    if not path.exists():
        raise ToolError(f"Overrides file not found: {path}")
    out: Dict[str, dict] = {}
    try:
        if path.suffix.lower() == ".json":
            for k, v in json.loads(path.read_text(encoding="utf-8")).items():
                out[k] = {"position": float(v)} if isinstance(v, (int, float)) else dict(v)
        else:
            with path.open(newline="", encoding="utf-8-sig") as fh:
                for row in csv.DictReader(fh):
                    ent: dict = {}
                    if (row.get("position_s") or "").strip():
                        ent["position"] = float(row["position_s"])
                    if (row.get("exclude") or "").strip().lower() in ("1", "true", "yes", "x"):
                        ent["exclude"] = True
                    out[row["file"].strip()] = ent
    except (ValueError, KeyError, json.JSONDecodeError, AttributeError) as exc:
        raise ToolError(f"Cannot read overrides file {path}: {exc}.  JSON: {{\"2 Center/clip.mp4\": 12.5}}  or "
                        "CSV header: file,position_s,exclude")
    return out


def _match_override(ov: Dict[str, dict], clip: Clip) -> Optional[dict]:
    if clip.rel in ov:
        return ov[clip.rel]
    return ov.get(clip.path.name)   # a bare file name works too (ambiguity is the user's to avoid)


def _trailing_number(c: Clip) -> Optional[int]:
    m = re.search(r"(\d+)$", c.path.stem)
    return int(m.group(1)) if m else None


def place_reference(ref: Angle, opts: Options, warnings: List[str]) -> Tuple[List[float], str]:
    """Provisional position of each reference clip (seconds, first clip = 0) and the method used.
    Back-to-back placement uses the AUDIO length of each clip (what we sync on), not the container's duration, which
    for spanned AVCHD/MTS files can be off by up to a second."""
    clips = ref.clips
    n = len(clips)
    if n == 0:
        raise ToolError(f"Reference angle {ref.number} has no clips")

    def audio_len(c: Clip) -> Optional[float]:
        return None if c.audio is None else len(c.audio) / opts.rate

    def sequential() -> List[float]:
        pos = [0.0]
        for a, b in zip(clips, clips[1:]):
            la = audio_len(a)
            if la is not None and b.audio is not None:
                pos.append(pos[-1] + a.audio_lead + la - b.audio_lead)     # audio of b continues where audio of a ends
            else:
                pos.append(pos[-1] + a.duration)
        return pos

    def check(pos: List[float], what: str) -> bool:
        for i in range(n - 1):
            if pos[i] + clips[i].duration > pos[i + 1] + 1.0 or pos[i + 1] < pos[i]:
                warnings.append(f"reference {what} placement rejected: {clips[i].path.name} and "
                                f"{clips[i + 1].path.name} overlap or are out of order")
                return False
        return True

    want = opts.ref_placement
    if n == 1:
        return [0.0], "single clip"
    if want in ("auto", "timecode") and all(c.tc_frames is not None for c in clips):
        base = clips[0]
        pos = [(c.tc_frames - base.tc_frames) / float(c.fps) for c in clips]
        if check(pos, "timecode"):
            return pos, "timecode"
        if want == "timecode":
            raise ToolError("--ref-placement timecode: the reference clips' timecodes overlap or are out of order")
    elif want == "timecode":
        raise ToolError("--ref-placement timecode: not every reference clip has a timecode")
    if want in ("auto", "creation") and all(c.creation is not None for c in clips) \
            and len({c.creation for c in clips}) == n:
        pos = [c.creation - clips[0].creation for c in clips]
        if check(pos, "creation_time"):
            return pos, "creation_time"
        if want == "creation":
            raise ToolError("--ref-placement creation: creation_time values overlap or are out of order")
    elif want == "creation":
        raise ToolError("--ref-placement creation: not every reference clip has a distinct creation_time")
    nums = [_trailing_number(c) for c in clips]
    spanned = all(v is not None for v in nums) and all(b - a == 1 for a, b in zip(nums, nums[1:]))
    return sequential(), "sequential (back-to-back" + (", consecutive file numbers = spanned recording)" if spanned else ")")


# ============================================================================ the analysis pipeline

class Analyzer:
    """Discover -> probe -> extract audio -> place the reference -> match slices of every other clip against it ->
    reach a consensus per clip in GLOBAL timeline coordinates -> enforce per-camera order -> verify along long clips ->
    search the gaps between neighbours for clips that did not match. See README 'How sync and placement work'."""

    TOL_CLUSTER = 1.0       # s: probes of one clip agree if their implied clip starts are this close
    TOL_COARSE = 6.0        # s: first-pass grouping, before the reference placement is refined from audio
    TOL_AGREE = 1.5         # s: allowed spread (drift) between agreeing probes of one clip
    WIN = 10.0              # s: half width of a verification window around the predicted position
    DRIFT = 3e-4            # allowed clock drift between two cameras (300 ppm) widens the tolerances on long clips

    def tol(self, c: Clip) -> float:
        """Cluster tolerance for one clip: 1 s plus the drift two free-running recorders could build up over it."""
        return self.TOL_CLUSTER + self.DRIFT * len(c.audio) / self.opts.rate

    def tol_agree(self, c: Clip) -> float:
        return self.TOL_AGREE + self.DRIFT * len(c.audio) / self.opts.rate

    def __init__(self, root: Path, opts: Options, progress=log, cancel=None):
        self.root, self.opts, self.progress, self.cancel = root, opts, progress, cancel
        self.warnings: List[str] = []
        self.dbg: List[str] = []
        self.votes: Dict[int, List[Vote]] = {}       # id(clip) -> votes
        self.probes: Dict[int, List[Probe]] = {}
        self.final_probes: Dict[int, List[Vote]] = {}

    # ---- small utilities
    def _check_cancel(self) -> None:
        if _cancelled(self.cancel):
            raise Cancelled("Cancelled.")

    def note(self, message: str, fraction: Optional[float] = None) -> None:
        _emit_progress(self.progress, message, fraction)

    def D(self, line: str) -> None:
        if self.opts.debug:
            self.dbg.append(line)

    def vx(self, v: Vote) -> float:
        return v.x_fixed if v.x_fixed is not None else self.ref_pos[v.j] + v.delta

    def cluster(self, c: Clip, tol: float, kinds=("full",), maxn: int = 3) -> List[Hyp]:
        items = [(self.vx(v), v) for v in self.votes.get(id(c), []) if v.kind in kinds]
        return cluster_votes(items, tol, maxn)

    def add_votes(self, c: Clip, probes: List[Probe], kind: str, ref_index: Optional[List[int]], thr: float,
                  seg_t0: float = 0.0, x_range: Optional[Tuple[float, float]] = None) -> int:
        """Turn correlation results into votes. Reference-clip searches (ref_index given) store the local delta so the
        reference placement can still be refined; window searches store the global x directly."""
        rate = self.opts.rate
        n = 0
        for p in probes:
            for j, peaks in p.results.items():
                for psr, lag in peaks:
                    if psr < thr:
                        continue
                    if ref_index is not None:
                        i = ref_index[j]
                        rc = self.ref_clips[i]
                        delta = lag / rate + rc.audio_lead - p.q / rate - c.audio_lead
                        v = Vote(c, p, i, psr, delta, kind)
                    else:
                        x = seg_t0 + lag / rate - p.q / rate - c.audio_lead
                        if x_range and not (x_range[0] - self.TOL_AGREE <= x <= x_range[1] + self.TOL_AGREE):
                            continue
                        v = Vote(c, p, -1, psr, x, kind, x_fixed=x)
                    self.votes.setdefault(id(c), []).append(v)
                    n += 1
        return n

    # ---- main entry
    def run(self) -> Plan:
        opts = self.opts
        require_tools()
        angles, warnings = discover_angles(self.root)
        self.warnings = warnings
        self.angles = angles
        by_num = {a.number: a for a in angles}
        if opts.ref not in by_num:
            raise ToolError(f"--ref {opts.ref}: no folder with that number. Angles found: "
                            + ", ".join(f"{a.number} ({a.name})" for a in angles))
        ref_angle = self.ref_angle = by_num[opts.ref]
        self.ov = ov = load_overrides(opts.overrides) if opts.overrides else {}
        clips = [c for a in angles for c in a.clips]
        if not clips:
            raise ToolError("No video files found in any angle folder "
                            f"(looked for {', '.join(sorted(VIDEO_EXTS))}).")
        # ---- probe media
        self._check_cancel()
        self.note(f"Probing {len(clips)} clip(s) in {len(angles)} angle(s)...", 0.02)
        with ThreadPoolExecutor(max_workers=max(1, opts.jobs)) as ex:
            futs = [ex.submit(probe_clip, c) for c in clips]
            for i, fut in enumerate(as_completed(futs), start=1):
                fut.result()
                self._check_cancel()
                _emit_fraction(self.progress, f"Probing {i}/{len(clips)}", 0.02 + 0.06 * i / max(1, len(clips)))
        for c in clips:
            if c.error:
                c.status = "skipped"
                c.notes.append(c.error)
                warnings.append(f"skipped {c.rel}: {c.error}")
        if any(c.error for c in ref_angle.clips):
            raise ToolError("Cannot read reference clip(s): " + ", ".join(c.rel for c in ref_angle.clips if c.error))

        # ---- timeline format
        first = ref_angle.clips[0]
        fps = self.fps = opts.fps or first.fps
        width, height = first.width, first.height
        if opts.fps and opts.fps != first.fps:
            warnings.append(f"--fps {fps_label(opts.fps)} overrides the detected {fps_label(first.fps)} fps")
        odd = [c for c in clips if not c.error and c.fps != fps]
        if odd:
            warnings.append(
                f"mixed frame rates: timeline is {fps_label(fps)} fps but " + ", ".join(
                    f"{c.rel} is {fps_label(c.fps)}" for c in odd[:6]) + (" ..." if len(odd) > 6 else "")
                + ". Resolve will conform these clips; check their sync after import (re-shoot or transcode if it drifts).")
        ok = [c for c in clips if not c.error]
        sizes = {(c.width, c.height) for c in ok}
        if len(sizes) > 1:
            self.note("note: angles have different resolutions: " + ", ".join(f"{w}x{h}" for w, h in sorted(sizes)))
        drop = bool(first.tc_drop)

        # ---- audio extraction
        ref_clips = self.ref_clips = ref_angle.clips

        def skip_audio(c: Clip) -> bool:
            o = _match_override(ov, c) or {}
            return "position" in o or bool(o.get("exclude"))
        need = [c for c in ok if c.has_audio and not skip_audio(c)]
        need_audio = list({id(c): c for c in need + [c for c in ref_clips if c.has_audio]}.values())
        self.note(f"Extracting audio ({opts.rate} Hz mono) from {len(need_audio)} clip(s)...", 0.08)

        def get_audio(c: Clip):
            try:
                c.audio = extract_audio(c, opts.rate, opts.cache_dir, cancel=self.cancel)
                c.silent = float(np.sqrt(np.mean(c.audio[::7].astype(np.float64) ** 2))) < 2.0
            except ToolError as exc:
                c.error = str(exc)
        with ThreadPoolExecutor(max_workers=max(1, opts.jobs)) as ex:
            futs = [ex.submit(get_audio, c) for c in need_audio]
            for i, fut in enumerate(as_completed(futs), start=1):
                fut.result()
                self._check_cancel()
                _emit_fraction(self.progress, f"Extracting audio {i}/{len(need_audio)}",
                               0.08 + 0.14 * i / max(1, len(need_audio)))
        for c in need_audio:
            if c.error and c.status != "skipped":
                c.status = "skipped"
                c.notes.append(c.error)
                warnings.append(f"skipped {c.rel}: {c.error}")

        # ---- provisional reference placement
        ref_pos, ref_method = place_reference(ref_angle, opts, warnings)
        self.ref_pos = ref_pos
        self.ref_method = ref_method
        self.ref_prov = list(ref_pos)
        self.ref_methods = [ref_method] * len(ref_clips)
        for i, c in enumerate(ref_clips):
            o = _match_override(ov, c)
            if o and "position" in o:
                ref_pos[i] = float(o["position"])
                self.ref_methods[i] = "manual"
        self.ref_prov = list(ref_pos)

        # ---- targets
        refs_with_audio = [(i, c) for i, c in enumerate(ref_clips) if c.audio is not None and not c.silent]
        if not refs_with_audio:
            raise ToolError("The reference angle has no usable audio (none, silent or undecodable). Pick another --ref.")
        self.ref_arrays = [c.audio for _, c in refs_with_audio]
        self.ref_index = [i for i, _ in refs_with_audio]
        targets: List[Clip] = []
        for a in angles:
            for c in a.clips:
                if a is ref_angle or c.status == "skipped":
                    continue
                o = _match_override(ov, c)
                if o and o.get("exclude"):
                    c.status, c.method = "flagged", "excluded by override"
                    c.notes.append("excluded by override file")
                    continue
                if o and "position" in o:
                    c.status, c.position, c.method = "placed", float(o["position"]), "manual"
                    continue
                if not c.has_audio:
                    c.status = "flagged"
                    c.notes.append("no audio track: cannot sync (add a manual offset in the overrides file)")
                    continue
                if c.silent:
                    c.status = "flagged"
                    c.notes.append("audio is silent: cannot sync")
                    continue
                targets.append(c)
        self.targets = targets

        # ---- stage 1: full search of a few slices per clip against every reference clip
        self.stage1()
        self.refine_reference()
        self.ref_sig = RefSignal(ref_clips, self.ref_pos, opts.rate)
        for i, c in enumerate(ref_clips):
            c.status, c.position, c.method = "placed", self.ref_pos[i], f"reference ({self.ref_methods[i]})"

        # ---- consensus + ordering, verification, neighbour-bounded search
        self.decide()
        for rnd in (1, 2):
            if not self.bounded_round(rnd):
                break
        self.finish_clips()
        plan = finalize(Plan(self.root, angles, opts, fps, width, height, drop, ref_method, warnings))
        plan.debug = self.build_debug()
        return plan

    # ---- stage 1
    def stage1(self) -> None:
        opts = self.opts
        n_full = lambda c: 5 if len(c.audio) / opts.rate > 2400 else 3
        probes = []
        for c in self.targets:
            ps = make_probes(c, opts.rate, opts.probe_s, count=n_full(c))
            self.probes[id(c)] = list(ps)
            probes += ps
        nrefs = max(1, len(self.ref_arrays))
        self.note(f"Correlating {len(self.targets)} clip(s) ({len(probes)} slices) against "
                  f"{len(self.ref_arrays)} reference clip(s)...", 0.25)

        def prog(j, secs):
            self.note(f"    vs reference clip {self.ref_clips[self.ref_index[j]].path.name}: {secs:.1f}s",
                      0.25 + 0.50 * (j + 1) / nrefs)
        self._check_cancel()
        correlate(self.ref_arrays, probes, opts.rate, opts.min_overlap_s, prog, cancel=self.cancel)
        for c in self.targets:
            self.add_votes(c, self.probes[id(c)], "full", self.ref_index, opts.min_psr)

    # ---- reference refinement
    def refine_reference(self) -> None:
        """Check the provisional reference placement against the audio of clips that matched TWO OR MORE reference
        clips. Each such clip says how far apart those reference clips really are (independent of how they were
        placed), so even a recorder that was stopped for minutes is found. Evidence rule: one clip with >=2 agreeing
        slices on each side, or two different clips agreeing within 0.5 s. The corrections are solved by least
        squares; moves under one frame are ignored; timecode/manual placements are trusted (only reported)."""
        J = len(self.ref_clips)
        fps = float(self.fps)
        self.ref_adj = np.zeros(J)
        self.ref_evidence: Dict[Tuple[int, int], Tuple[float, int, bool]] = {}
        if J < 2:
            return
        # (j, k) -> [(d, clip, strong, score)]  where d = (clip start seen via j) - (clip start seen via k) = how far
        # reference clip k must move so that the two views agree
        cons: Dict[Tuple[int, int], list] = {}
        for c in self.targets:
            per_ref: Dict[int, List[Hyp]] = {}
            for j in range(J):
                items = [(v.delta, v) for v in self.votes.get(id(c), []) if v.kind == "full" and v.j == j]
                if items:
                    per_ref[j] = cluster_votes(items, self.tol(c), 2)
            for j in sorted(per_ref):
                for k in sorted(per_ref):
                    if k <= j:
                        continue
                    for hj in per_ref[j]:
                        for hk in per_ref[k]:
                            d = (self.ref_pos[j] + hj.x) - (self.ref_pos[k] + hk.x)
                            cons.setdefault((j, k), []).append(
                                (d, c, hj.support >= 2 and hk.support >= 2, hj.score + hk.score))
        accepted = []      # (j, k, d, n_clips, strong): candidate corrections, judged below by how much audio they explain
        for (j, k), lst in cons.items():
            lst.sort(key=lambda t: t[0])
            best = None
            for i in range(len(lst)):
                m = i
                while m < len(lst) and lst[m][0] - lst[i][0] <= 0.5:
                    m += 1
                grp = lst[i:m]
                clips = {id(t[1]) for t in grp}
                strong = any(t[2] for t in grp)
                key = (len(clips) + (1 if strong else 0), sum(t[3] for t in grp))
                if best is None or key > best[0]:
                    best = (key, grp, clips, strong)
            _, grp, clips, strong = best
            if len(clips) >= 2 or strong:
                d = float(np.median([t[0] for t in grp]))
                if abs(d) > 1.0 / fps:
                    accepted.append((j, k, d, len(clips), strong))
                    self.ref_evidence[(j, k)] = (d, len(clips), strong)
                else:
                    self.D(f"reference clips {self.ref_clips[j].path.name} / {self.ref_clips[k].path.name}: "
                           f"{len(clips)} clip(s) confirm the provisional spacing (d={d:+.3f}s)")
        if not accepted:
            return
        locked = [m in ("timecode", "manual") for m in self.ref_methods]
        parent = list(range(J))

        def find(a):
            while parent[a] != a:
                parent[a] = parent[parent[a]]
                a = parent[a]
            return a
        for j, k, *_ in accepted:
            parent[find(k)] = find(j)
        comps: Dict[int, List[int]] = {}
        for j in range(J):
            comps.setdefault(find(j), []).append(j)
        anchors = {j for j in range(J) if locked[j]}
        for members in comps.values():
            if not any(m in anchors for m in members):
                anchors.add(min(members))
        free = [j for j in range(J) if j not in anchors]
        adj = np.zeros(J)
        if free:
            col = {j: i for i, j in enumerate(free)}
            rows, rhs, wts = [], [], []
            for j, k, d, n, strong in accepted:
                row = np.zeros(len(free))
                if k in col:
                    row[col[k]] += 1.0
                if j in col:
                    row[col[j]] -= 1.0
                if not row.any():
                    continue
                rows.append(row)
                rhs.append(d)          # adj_k - adj_j = d
                wts.append(float(n + (1 if strong else 0)))
            if rows:
                A, b, w = np.array(rows), np.array(rhs), np.array(wts)
                sol, *_ = np.linalg.lstsq(A * w[:, None], b * w, rcond=None)
                for j, i in col.items():
                    adj[j] = sol[i]
        # locked clips: report disagreement only
        for j, k, d, n, strong in accepted:
            if (locked[j] or locked[k]) and abs(d) > 1.5 / fps:
                moved = self.ref_clips[k if not locked[k] else j].path.name
                self.warnings.append(
                    f"audio from {n} clip(s) suggests {self.ref_clips[k].path.name} sits {d:+.3f}s from where "
                    f"{self.ref_clips[j].path.name} implies ({'timecode' if self.ref_method == 'timecode' else 'manual'} "
                    f"placement kept; {moved} was adjusted if it was free)")
        adj[np.abs(adj) < 1.0 / fps] = 0.0
        adj = self.judge_adjustments(adj)
        notes = []
        for j in range(J):
            if adj[j] == 0.0 or locked[j]:
                continue
            ev = [(n, strong) for (a_, b_), (d_, n, strong) in self.ref_evidence.items() if j in (a_, b_)]
            nmax = max((e[0] for e in ev), default=0)
            self.ref_pos[j] += float(adj[j])
            self.ref_methods[j] = (f"{self.ref_methods[j].split(' [')[0]} [audio-adjusted {adj[j]:+.3f}s from "
                                   f"{nmax} clip(s)]")
            notes.append(f"{self.ref_clips[j].path.name} {adj[j]:+.3f}s")
        if notes:
            self.warnings.append("reference clips moved from the audio of clips that span them (the reference recorder "
                                 "was stopped, or its files are not exactly back-to-back): " + "; ".join(notes))
        self.ref_adj = adj

    def placement_score(self, adj: np.ndarray) -> float:
        """How much of the matched audio is explained by one consistent position per clip, if the reference clips
        are moved by `adj`. Repeated passages (a looped song) explain the same votes under several placements; moving
        a reference clip only pays off when it makes MORE slices agree, which a real gap does and a loop does not."""
        total = 0.0
        for c in self.targets:
            items = [(self.ref_pos[v.j] + adj[v.j] + v.delta, v) for v in self.votes.get(id(c), []) if v.kind == "full"]
            hs = cluster_votes(items, self.tol(c), 1) if items else []
            if hs:
                total += hs[0].support + 0.001 * hs[0].score
        return total

    def judge_adjustments(self, adj: np.ndarray) -> np.ndarray:
        base = self.placement_score(np.zeros_like(adj))
        full = self.placement_score(adj)
        names = lambda a: ", ".join(f"{self.ref_clips[j].path.name} {a[j]:+.2f}s" for j in range(len(a)) if a[j] != 0.0)
        if not adj.any():
            return adj
        if full < base + 0.5:
            self.D(f"rejected reference adjustment ({names(adj)}): it explains {full:.2f} vs {base:.2f} for the provisional "
                   "placement (a repeated passage in the audio, not a real gap)")
            return np.zeros_like(adj)
        out = adj.copy()
        for j in range(len(adj)):                          # drop individual moves that do not help
            if out[j] == 0.0:
                continue
            trial = out.copy()
            trial[j] = 0.0
            if full - self.placement_score(trial) < 0.5:
                self.D(f"dropped adjustment of {self.ref_clips[j].path.name} ({out[j]:+.2f}s): no extra slices agree")
                out = trial
        return out

    # ---- consensus and ordering
    def hyps_for(self, c: Clip) -> List[Hyp]:
        return self.cluster(c, self.tol(c), ("full",), 3)

    def decide(self) -> None:
        """Pick one hypothesis per clip so that, within every camera, the clips are in file-name order and do not
        overlap (maximising total evidence); reject ambiguous single-slice matches; then verify along each chosen
        clip and accept or flag it."""
        opts = self.opts
        self.chosen: Dict[int, Optional[Hyp]] = {}
        self.reject_reason: Dict[int, str] = {}
        for a in self.angles:
            if a is self.ref_angle:
                continue
            seq = [c for c in a.clips if c in self.targets]
            hyps = {id(c): self.hyps_for(c) for c in seq}
            if opts.order_check:
                choice = self.order_dp(seq, hyps)
            else:
                choice = {id(c): (hyps[id(c)][0] if hyps[id(c)] else None) for c in seq}
            for k, c in enumerate(seq):
                h = choice.get(id(c))
                if h is None:
                    hs = hyps[id(c)]
                    if not hs:
                        best = max((p.best_psr for p in self.probes.get(id(c), [])), default=0.0)
                        self.reject_reason[id(c)] = (f"no slice matched the reference (best score {best:.1f} < "
                                                     f"{opts.min_psr:g}): unrelated audio, too quiet, or outside the "
                                                     "reference's coverage")
                    else:
                        b = hs[0]
                        self.reject_reason[id(c)] = (
                            f"best match at {b.x:.1f}s ({b.support} slice(s), PSR {max(v.psr for v in b.votes):.1f}) "
                            "conflicts with the order/overlap of this camera's other clips")
                else:
                    alts = [x for x in hyps[id(c)] if x is not h]
                    if opts.order_check:     # only positions that fit between the neighbours count
                        pc = next((p for p in reversed(seq[:k]) if choice.get(id(p))), None)
                        nc = next((p for p in seq[k + 1:] if choice.get(id(p))), None)
                        alts = [x for x in alts
                                if (pc is None or x.x >= choice[id(pc)].x + pc.duration - 1.0)
                                and (nc is None or x.x + c.duration <= choice[id(nc)].x + 1.0)]
                    other = self.ambiguous(c, h, alts)
                    if other is not None:
                        self.reject_reason[id(c)] = (
                            f"ambiguous: matches about equally well at {h.x:.1f}s and {other.x:.1f}s (repeated music?) "
                            "and only one slice supports each; left out. Use the overrides file.")
                        h = None
                self.chosen[id(c)] = h
        for a in self.angles:
            if a is self.ref_angle:
                continue
            for c in a.clips:
                if c in self.targets:
                    self.try_accept(c, self.chosen.get(id(c)), stage="stage 1")

    def order_dp(self, seq: List[Clip], hyps: Dict[int, List[Hyp]]) -> Dict[int, Optional[Hyp]]:
        """Weighted chain: choose at most one hypothesis per clip, in file order, x_next >= x_prev + dur_prev - tol."""
        tol = 1.0
        nodes = [(k, h) for k, c in enumerate(seq) for h in hyps[id(c)]]
        best: Dict[int, Tuple[float, Optional[int]]] = {}
        for idx, (k, h) in enumerate(nodes):
            val, prev = h.score, None
            for idx2, (k2, h2) in enumerate(nodes[:idx]):
                if k2 < k and h.x >= h2.x + seq[k2].duration - tol and best[idx2][0] + h.score > val:
                    val, prev = best[idx2][0] + h.score, idx2
            best[idx] = (val, prev)
        out: Dict[int, Optional[Hyp]] = {id(c): None for c in seq}
        if nodes:
            idx = max(best, key=lambda i: best[i][0])
            while idx is not None:
                out[id(seq[nodes[idx][0]])] = nodes[idx][1]
                idx = best[idx][1]
        return out

    # ---- verification and acceptance
    def verify(self, c: Clip, x: float) -> Tuple[List[Vote], int]:
        """Extra slices every --probe-spacing seconds along the clip, each searched only in a +-10 s window around
        where the consensus says it should be (cheap). Returns (matching votes, number of windows that overlap the reference)."""
        opts = self.opts
        rate = opts.rate
        P = int(opts.probe_s * rate)
        n = len(c.audio)
        if n <= int(1.25 * P):
            return [], 0
        spacing = max(P, int(opts.probe_spacing_s * rate))
        taken = [p.q for p in self.probes.get(id(c), []) if p.kind == "full"]
        starts = sorted({s for s in list(range(0, n - P + 1, spacing)) + [n - P]
                         if all(abs(s - t) > P // 2 for t in taken)})
        if len(starts) > 120:
            starts = [starts[int(i)] for i in np.linspace(0, len(starts) - 1, 120)]
        votes, covered = [], 0
        for q in starts:
            if len(c.audio[q:q + P]) < P or float(np.sqrt(np.mean(c.audio[q:q + P].astype(np.float64) ** 2))) < 2.0:
                continue
            gstart = x + c.audio_lead + q / rate
            seg, cov, g0 = self.ref_sig.segment(gstart - self.WIN, gstart + P / rate + self.WIN)
            if cov < 0.7:
                continue
            covered += 1
            pr = Probe(c, q, P, "verify", group=1000000 + q)
            self._check_cancel()
            _emit_fraction(self.progress, f"Verifying {c.path.name}", 0.78)
            correlate([seg], [pr], rate, 0.95 * P / rate, cancel=self.cancel)
            self.probes.setdefault(id(c), []).append(pr)
            thr = threshold_for(len(seg) - P, opts.min_psr)
            self.add_votes(c, [pr], "verify", None, thr, seg_t0=g0)
            votes += [v for v in self.votes[id(c)] if v.probe is pr]
        return votes, covered

    def expected_probes(self, c: Clip, x: float) -> int:
        """How many independent stage-1 slices should overlap the reference if the clip really starts at x."""
        rate = self.opts.rate
        groups = set()
        for p in self.probes.get(id(c), []):
            if p.kind == "full":
                g = x + c.audio_lead + p.q / rate
                if self.ref_sig.coverage(g, g + p.length / rate) >= 0.7:
                    groups.add(p.group if p.group >= 0 else id(p))
        return len(groups)

    def ambiguous(self, c: Clip, h: Hyp, alts: List[Hyp]) -> Optional[Hyp]:
        """Refuse to guess between positions that look equally good: another position backed by at least as many
        independent slices and a comparable score (a looped song matches in several places, noise in many).
        Clearly better-supported hypotheses win outright."""
        tol = self.tol(c)
        frac = 0.75 if h.support < 2 else 0.85
        for a in alts:
            if abs(a.x - h.x) > tol and a.support >= h.support and a.score >= frac * h.score:
                return a
        return None

    def try_accept(self, c: Clip, hyp: Optional[Hyp], stage: str, lone_psr: Optional[float] = None) -> bool:
        """Accept `hyp` for clip c (after verification) or flag it. A lone supporting slice must reach `lone_psr`."""
        opts = self.opts
        lone_psr = opts.min_psr if lone_psr is None else lone_psr
        if hyp is None:
            c.status = "flagged"
            c.reason = self.reject_reason.get(id(c), "no consensus position found")
            c.psr = c.best_psr = max((p.best_psr for p in self.probes.get(id(c), [])), default=None)
            return False
        vver, covered = self.verify(c, hyp.x)
        gkey = lambda v: v.probe.group if v.probe.group >= 0 else id(v.probe)
        agree = {gkey(v): v for v in hyp.votes}
        for v in vver:
            if abs(self.vx(v) - hyp.x) <= self.tol_agree(c):
                cur = agree.get(gkey(v))
                if cur is None or v.psr > cur.psr:
                    agree[gkey(v)] = v
        support = len(agree)
        expected = self.expected_probes(c, hyp.x) + covered
        c.best_psr = max(v.psr for v in agree.values())
        if support < 2 and c.best_psr < lone_psr:               # relaxed window thresholds never justify a lone slice
            c.status = "flagged"
            c.psr = c.best_psr
            c.probes_ok, c.probes_total = support, expected
            c.reason = (f"weak: a single slice matched at {hyp.x:.1f}s with PSR {c.best_psr:.1f} < {lone_psr:g}; "
                        "left out. Use the overrides file or lower --min-psr.")
            return False
        if support >= 2 or (support >= 1 and expected <= 1):
            xs = sorted(self.vx(v) for v in agree.values())
            c.position = float(np.median(xs))
            c.psr = c.best_psr
            c.probes_ok, c.probes_total = support, max(expected, support)
            c.drift_ms = (xs[-1] - xs[0]) * 1000.0 if len(xs) > 1 else None
            c.method = f"audio, {support}/{max(expected, support)} slices agree" + ("" if stage == "stage 1" else f" ({stage})")
            c.status = "placed"
            c.reason = ""
            c.low_conf = support < 2 or c.best_psr < opts.low_conf_psr
            if c.low_conf:
                why = ("only one slice overlaps the reference" if support < 2 else f"best PSR {c.best_psr:.1f} < {opts.low_conf_psr:g}")
                c.notes.append(f"low confidence ({why}); placed, but check this clip's sync in Resolve")
            if c.drift_ms is not None and c.drift_ms > 1000.0 / float(self.fps):
                qs = np.array([v.probe.q / opts.rate for v in agree.values()])
                ppm = ""
                if len(qs) >= 3 and qs.max() - qs.min() > 60:
                    slope = np.polyfit(qs, np.array([self.vx(v) for v in agree.values()]), 1)[0]
                    ppm = f" (about {slope * 1e6:+.0f} ppm)"
                c.notes.append(f"audio drifts {c.drift_ms:.0f} ms between the first and last matching slice{ppm}; "
                               "synced at the median, so the ends are off by about half of that")
            c.agree_votes = list(agree.values())
            return True
        c.status = "flagged"
        c.psr = c.best_psr
        c.probes_ok, c.probes_total = support, expected
        c.reason = (f"unconfirmed: only {support} of {expected} slices that should overlap the reference matched at "
                    f"{hyp.x:.1f}s; left out. Check with --debug-probes or use the overrides file.")
        return False

    # ---- neighbour-bounded search
    def bounded_round(self, rnd: int) -> bool:
        """For clips still unplaced: their camera's neighbours bound where they can be (no overlap, file order),
        so search only the reference between them. Narrow searches need a lower PSR for the same false-alarm rate."""
        opts = self.opts
        rate = opts.rate
        progress_made = False
        for a in self.angles:
            if a is self.ref_angle:
                continue
            clips = [c for c in a.clips]
            for k, c in enumerate(clips):
                if c not in self.targets or c.status == "placed" or c.audio is None:
                    continue
                prev = next((p for p in reversed(clips[:k]) if p.status == "placed" and p.position is not None), None)
                nxt = next((p for p in clips[k + 1:] if p.status == "placed" and p.position is not None), None)
                D = len(c.audio) / rate
                lo = (prev.position + prev.duration - 1.0) if (prev and opts.order_check) else self.ref_sig.t_min - D + opts.min_overlap_s
                hi = (nxt.position - D + 1.0) if (nxt and opts.order_check) else self.ref_sig.t_max - opts.min_overlap_s
                if hi < lo:
                    continue            # no room between the neighbours: leave flagged (ordering conflict)
                g0 = lo + c.audio_lead
                g1 = hi + c.audio_lead + D
                seg, cov, t0 = self.ref_sig.segment(g0, g1)
                if cov < 0.1 or len(seg) < int(opts.min_overlap_s * rate) * 2:
                    continue
                ps = make_probes(c, rate, opts.probe_s, count=8, kind="bounded")
                if not ps:
                    continue
                self._check_cancel()
                correlate([seg], ps, rate, opts.min_overlap_s, cancel=self.cancel)
                self.probes[id(c)] = self.probes.get(id(c), []) + ps
                thr = threshold_for((hi - lo) * rate + 1, opts.min_psr)
                self.votes[id(c)] = [v for v in self.votes.get(id(c), []) if v.kind != "bounded"]
                self.add_votes(c, ps, "bounded", None, thr, seg_t0=t0, x_range=(lo, hi))
                items = [(self.vx(v), v) for v in self.votes[id(c)] if v.kind == "bounded"]
                hyps = cluster_votes(items, self.tol(c), 1)
                if not hyps:
                    continue
                hyps_all = cluster_votes(items, self.tol(c), 3)
                other = self.ambiguous(c, hyps_all[0], hyps_all[1:])
                if other is not None:
                    c.reason = (f"ambiguous: between its neighbours it matches about equally well at {hyps_all[0].x:.1f}s and "
                                f"{other.x:.1f}s; left out. Use the overrides file.")
                    continue
                self.D(f"bounded search ({rnd}) {c.rel}: window x in [{lo:.1f}, {hi:.1f}] s, threshold {thr:.1f}, "
                       f"best hypothesis x={hyps[0].x:.2f}s support={hyps[0].support}")
                if self.try_accept(c, hyps[0], lone_psr=opts.min_psr + 2.0,
                                   stage=f"bounded by neighbours {prev.path.name if prev else '-'} / {nxt.path.name if nxt else '-'}"):
                    progress_made = True
        return progress_made

    def finish_clips(self) -> None:
        for a in self.angles:
            for c in a.clips:
                if c.status == "pending":
                    c.status = "flagged"
                    c.notes.append("not analysed")
                elif c.status == "flagged" and c.reason:
                    c.notes.append(c.reason)

    # ---- debug output
    def build_debug(self) -> List[str]:
        if not self.opts.debug:
            return []
        rate = self.opts.rate
        L = ["# multicam_sync --debug-probes", f"# version {__version__}; rate {rate} Hz; probe {self.opts.probe_s:g}s; "
             f"min_psr {self.opts.min_psr:g}; timeline fps {fps_label(self.fps)}", "",
             "## Reference clips (position = clip start on the timeline; audio length is what back-to-back placement uses)",
             "ref_clip\tvideo_dur_s\taudio_len_s\taudio_lead_s\tprovisional_pos_s\tfinal_pos_s\tmethod"]
        for i, c in enumerate(self.ref_clips):
            al = f"{len(c.audio) / rate:.3f}" if c.audio is not None else "-"
            L.append(f"{c.path.name}\t{c.duration:.3f}\t{al}\t{c.audio_lead:.3f}\t{self.ref_prov[i]:.3f}\t{self.ref_pos[i]:.3f}\t{self.ref_methods[i]}")
        L += ["", "## Probes (one line per peak above threshold; 'x' = implied start of the CLIP on the timeline, seconds)",
              "clip\tstatus\tfinal_pos_s\tprobe_kind\tprobe_at_s\tref_clip\tpeak_psr\tx_s\tverdict"]
        for a in self.angles:
            for c in a.clips:
                if c not in self.targets:
                    continue
                fin = c.position if c.status == "placed" else None
                agree_ids = {id(v.probe) for v in getattr(c, "agree_votes", [])}
                for p in self.probes.get(id(c), []):
                    vs = [v for v in self.votes.get(id(c), []) if v.probe is p]
                    if not vs:
                        L.append(f"{c.rel}\t{c.status}\t{'-' if fin is None else f'{fin:.2f}'}\t{p.kind}\t{p.q / rate:.1f}\t-\t{p.best_psr:.1f}\t-\tno peak above threshold")
                    for v in sorted(vs, key=lambda v: -v.psr):
                        x = self.vx(v)
                        verdict = "(clip not placed)" if fin is None else ("AGREES" if abs(x - fin) <= self.tol_agree(c) else f"off by {x - fin:+.1f}s")
                        rc = self.ref_clips[v.j].path.name if v.j >= 0 else "window"
                        L.append(f"{c.rel}\t{c.status}\t{'-' if fin is None else f'{fin:.2f}'}\t{p.kind}\t{p.q / rate:.1f}\t{rc}\t{v.psr:.1f}\t{x:.2f}\t{verdict}")
                for n in c.notes:
                    L.append(f"{c.rel}\tNOTE\t\t\t\t\t\t\t{n}")
        L += [""] + self.dbg
        return L


def analyze(root: Path, opts: Options, progress=log, cancel=None) -> Plan:
    """Discover, probe, extract audio, sync. Returns a Plan holding the placed clips (not yet written anywhere).

    `progress` receives a message string. If it accepts a second argument, that argument is a fraction from 0 to 1.
    `cancel` is a threading.Event or a zero-arg callable; when it is set, the run raises Cancelled."""
    return Analyzer(root, opts, progress, cancel).run()


def finalize(plan: Plan) -> Plan:
    """Convert seconds to frames on the output timeline: shift so the earliest placed clip is at 0, trim overlaps."""
    placed = plan.placed()
    if not placed:
        raise ToolError("Nothing could be placed on the timeline (every clip was skipped or flagged).")
    fps = plan.fps
    origin = min(c.position for c in placed)
    for c in placed:
        c.offset_frames = int(round((c.position - origin) * float(fps)))
        c.dur_frames = max(1, int(math.floor(c.duration * float(fps) + 1e-6)))
    for a in plan.angles:
        lane = sorted((c for c in a.clips if c.status == "placed"), key=lambda c: c.offset_frames)
        for x, y in zip(lane, lane[1:]):
            over = x.offset_frames + x.dur_frames - y.offset_frames
            if over > 0:
                x.dur_frames -= over
                x.notes.append(f"tail trimmed {over} frame(s) where it overlaps {y.path.name}")
                if over > 2:
                    plan.warnings.append(f"angle {a.number}: {x.path.name} overlaps {y.path.name} by {over} frames; "
                                         "the earlier clip was trimmed in the timeline (media untouched)")
    plan.duration_frames = max(c.offset_frames + c.dur_frames for c in placed)
    for k, a in enumerate(plan.angles, start=1):
        if not any(c.status == "placed" for c in a.clips):
            later = k < len(plan.angles)
            plan.warnings.append(
                f"angle {k} (folder {a.number}, {a.name!r}) has NO clips in the timeline" + (
                    "; its track will be empty, so Resolve may renumber the later angles when converting to a "
                    "multicam. Fix its clips with the overrides file first." if later else "."))
    return plan


# ============================================================================ FCPXML writer

def _rate_name(fps: Fraction) -> str:
    return {Fraction(24000, 1001): "2398", Fraction(30000, 1001): "2997", Fraction(60000, 1001): "5994"}.get(
        fps, str(int(fps)) if fps.denominator == 1 else f"{float(fps):g}")


class _Ids:
    def __init__(self):
        self.n = 0

    def __call__(self) -> str:
        self.n += 1
        return f"r{self.n}"


def _resources(plan: Plan, root: ET.Element, ids: _Ids):
    """<resources>: sequence format, one format per distinct clip format, one asset per placed clip."""
    res = ET.SubElement(root, "resources")
    seq_fmt = ids()
    fd = 1 / plan.fps
    ET.SubElement(res, "format", id=seq_fmt, name=f"FFVideoFormat{plan.height}p{_rate_name(plan.fps)}",
                  frameDuration=fmt_time(fd), width=str(plan.width), height=str(plan.height))
    fmts: Dict[tuple, str] = {(plan.width, plan.height, plan.fps): seq_fmt}
    assets: Dict[int, str] = {}
    for c in plan.placed():
        key = (c.width, c.height, c.fps)
        if key not in fmts:
            fid = ids()
            fmts[key] = fid
            ET.SubElement(res, "format", id=fid, name=f"FFVideoFormat{c.height}p{_rate_name(c.fps)}",
                          frameDuration=fmt_time(1 / c.fps), width=str(c.width), height=str(c.height))
        aid = ids()
        assets[id(c)] = aid
        start = Fraction(c.tc_frames) / c.fps if c.tc_frames is not None else Fraction(0)
        n = int(round(c.duration * float(c.fps)))
        at = dict(id=aid, name=c.path.stem, src=c.path.resolve().as_uri(), start=fmt_time(start),
                  duration=fmt_time(Fraction(n) / c.fps), hasVideo="1", format=fmts[key])
        if c.has_audio:
            at.update(hasAudio="1", audioSources="1", audioChannels=str(max(1, c.audio_channels)))
            rk = {32000: "32k", 44100: "44.1k", 48000: "48k", 88200: "88.2k", 96000: "96k"}.get(c.audio_rate)
            if rk:
                at["audioRate"] = rk
        ET.SubElement(res, "asset", **at)
    return res, seq_fmt, assets


def _asset_start(c: Clip) -> Fraction:
    return Fraction(c.tc_frames) / c.fps if c.tc_frames is not None else Fraction(0)


def _lane_items(clips: List[Clip], total: int) -> List[Tuple[int, int, Optional[Clip]]]:
    """Contiguous (offset_frames, dur_frames, clip-or-None-for-gap) covering [0, total)."""
    items, cur = [], 0
    for c in sorted(clips, key=lambda c: c.offset_frames):
        if c.offset_frames > cur:
            items.append((cur, c.offset_frames - cur, None))
        items.append((c.offset_frames, c.dur_frames, c))
        cur = c.offset_frames + c.dur_frames
    if cur < total:
        items.append((cur, total - cur, None))
    return items


def _finish(root: ET.Element) -> bytes:
    ET.indent(root, space="  ")
    body = ET.tostring(root, encoding="unicode")
    return ('<?xml version="1.0" encoding="UTF-8"?>\n<!DOCTYPE fcpxml>\n\n' + body + "\n").encode("utf-8")


def _tcf(plan: Plan) -> str:
    return "DF" if plan.drop else "NDF"


def _clip_el(parent, c: Clip, assets, fmt_id, plan: Plan, offset: Fraction, lane: Optional[int]):
    fd = 1 / plan.fps
    attrs = dict(ref=assets[id(c)], name=c.path.stem, offset=fmt_time(offset), start=fmt_time(_asset_start(c)),
                 duration=fmt_time(c.dur_frames * fd), format=fmt_id, tcFormat=_tcf(plan))
    if lane:
        attrs["lane"] = str(lane)
    return ET.SubElement(parent, "asset-clip", **attrs)


def library_location(folder: Path) -> str:
    """file URL of the gig folder (the parent of the angle folders), with a trailing slash.

    Resolve 18.6 rejects an FCPXML whose <event> is not inside <library>, with
    'Unable to find inherited value for key "library"'. The location is percent-encoded
    (spaces become %20) and ends with a slash because it names a directory.
    """
    uri = folder.resolve().as_uri()
    return uri if uri.endswith("/") else uri + "/"


def _bars_pieces(span_start: int, span_dur: int, bars) -> List[Tuple[int, int]]:
    """One piece per gap in generator mode; clip mode repeats the cached movie."""
    if bars is None:
        return []
    if bars.mode == "generator":
        return [(span_start, span_dur)]
    from bars import tile_gap
    return tile_gap(span_start, span_dur, bars.frames)


def _add_bars_resource(res: ET.Element, ids: _Ids, plan: Plan, seq_fmt: str, bars) -> str:
    """The one bars asset, or the experimental Color Bars effect. Returns its id."""
    if bars.mode == "generator":
        from bars import COLOR_BARS_UID
        eid = ids()
        ET.SubElement(res, "effect", id=eid, name="Color Bars", uid=COLOR_BARS_UID)
        return eid
    aid = ids()
    fd = 1 / plan.fps
    ET.SubElement(res, "asset", id=aid, name="SMPTE Color Bars", src=Path(bars.path).resolve().as_uri(),
                  start="0s", duration=fmt_time(bars.frames * fd), hasVideo="1", hasAudio="1",
                  audioSources="1", audioChannels="2", audioRate="48k", format=seq_fmt)
    return aid


def _filler_el(parent, plan: Plan, seq_fmt: str, ref: str, name: str, offset: Fraction, duration: Fraction,
               lane: Optional[int], bars):
    """One bars stretch. ``offset`` and ``duration`` are already timeline seconds.

    The media in-point is 0. Spine items pass a timeline offset; a connected item passes
    the same offset expressed in its parent's time, which the caller has already computed.
    """
    if bars.mode == "generator":
        attrs = dict(ref=ref, name=name, offset=fmt_time(offset), start="0s", duration=fmt_time(duration))
        if lane:
            attrs["lane"] = str(lane)
        return ET.SubElement(parent, "video", **attrs)
    attrs = dict(ref=ref, name=name, offset=fmt_time(offset), start="0s", duration=fmt_time(duration),
                 format=seq_fmt, tcFormat=_tcf(plan))
    if lane:
        attrs["lane"] = str(lane)
    return ET.SubElement(parent, "asset-clip", **attrs)


def build_fcpxml(plan: Plan, name: str, bars=None) -> bytes:
    """Stacked-lanes timeline: angle 1 on the primary storyline (V1), angle 2 on lane 1 (V2), and so on.
    --reverse-lanes puts angle 1 on the top lane instead.  Gaps keep each lane contiguous.

    The event sits in <library location="file:///.../">. Resolve 18.6 needs that wrapper.
    When ``bars`` is set, each gap (before, between, and after the real clips) is SMPTE bars
    on that same lane, so an empty stretch does not drop the angle number."""
    fd = 1 / plan.fps
    total = plan.duration_frames
    ids = _Ids()
    root = ET.Element("fcpxml", version=FCPXML_VERSION)
    res, seq_fmt, assets = _resources(plan, root, ids)
    bars_ref = _add_bars_resource(res, ids, plan, seq_fmt, bars) if bars is not None else None
    lib = ET.SubElement(root, "library", location=library_location(plan.root))
    ev = ET.SubElement(lib, "event", name=name)
    proj = ET.SubElement(ev, "project", name=f"{name} (synced angles)")
    seq = ET.SubElement(proj, "sequence", format=seq_fmt, duration=fmt_time(total * fd), tcStart="0s",
                        tcFormat=_tcf(plan), audioLayout="stereo", audioRate="48k")
    spine = ET.SubElement(seq, "spine")
    n = len(plan.angles)
    lane_of = {a.number: (n - 1 - k if plan.opts.reverse_lanes else k) for k, a in enumerate(plan.angles)}
    spine_angle = next(a for a in plan.angles if lane_of[a.number] == 0)
    # primary storyline: angle on lane 0; every other lane is connected to the spine item under it.
    # With bars, a gap is one or more bars clips instead of a <gap>, still on this same lane.
    from bars import lane_spans
    prim = lane_spans([c for c in spine_angle.clips if c.status == "placed"], total)
    prim_starts, prim_pstart, spine_els, prim_pieces = [], [], [], []
    spine_index = next(i for i, a in enumerate(plan.angles) if a is spine_angle)
    spine_label = bars_name(spine_index + 1, spine_angle.name) if bars is not None else ""
    for span in prim:
        if span.clip is not None:
            el = _clip_el(spine, span.clip, assets, seq_fmt, plan, span.start * fd, None)
            prim_starts.append(span.start)
            prim_pstart.append(_asset_start(span.clip))
            spine_els.append(el)
            prim_pieces.append((span.start, span.dur))
        elif bars is not None:
            for off, dur in _bars_pieces(span.start, span.dur, bars):
                el = _filler_el(spine, plan, seq_fmt, bars_ref, spine_label, off * fd, dur * fd, None, bars)
                prim_starts.append(off)
                prim_pstart.append(Fraction(0))
                spine_els.append(el)
                prim_pieces.append((off, dur))
        else:
            el = ET.SubElement(spine, "gap", name="Gap", offset=fmt_time(span.start * fd), start="0s",
                               duration=fmt_time(span.dur * fd))
            prim_starts.append(span.start)
            prim_pstart.append(Fraction(0))
            spine_els.append(el)
            prim_pieces.append((span.start, span.dur))
    for k, a in enumerate(plan.angles):
        lane = lane_of[a.number]
        if lane == 0:
            continue
        label = bars_name(k + 1, a.name) if bars is not None else ""
        for span in lane_spans([c for c in a.clips if c.status == "placed"], total):
            pieces = [(span.start, span.dur, span.clip)] if span.clip is not None or bars is None else [
                (off, dur, None) for off, dur in _bars_pieces(span.start, span.dur, bars)]
            if span.clip is None and bars is None:
                continue
            for off, dur, clip in pieces:
                parent = bisect.bisect_right(prim_starts, off) - 1
                if parent < 0:
                    parent = 0
                # a connected clip's offset is in the parent's own time: parent start + distance into the parent
                child_off = prim_pstart[parent] + (off - prim_pieces[parent][0]) * fd
                if clip is not None:
                    _clip_el(spine_els[parent], clip, assets, seq_fmt, plan, child_off, lane)
                else:
                    _filler_el(spine_els[parent], plan, seq_fmt, bars_ref, label, child_off, dur * fd, lane, bars)
    _attach_sync_metadata(seq, plan)
    return _finish(root)


def bars_name(index: int, folder_name: str) -> str:
    from bars import bars_clip_name
    return bars_clip_name(index, folder_name)


def _attach_sync_metadata(seq: ET.Element, plan: Plan) -> None:
    """Hash of the sidecar, after the spine. Omitted until a sidecar has been stamped, so older callers stay put."""
    digest = getattr(plan, "mcsync_sha256", None)
    if not digest:
        return
    meta = ET.SubElement(seq, "metadata")
    for key, value in (
        ("com.multicam-folder-sync.version", __version__),
        ("com.multicam-folder-sync.sidecar", getattr(plan, "mcsync_sidecar", "") or ""),
        ("com.multicam-folder-sync.sha256", digest),
    ):
        ET.SubElement(meta, "md", key=key, value=str(value), type="string")


def build_multicam_fcpxml(plan: Plan, name: str, bars=None) -> bytes:
    """A real multicam (one mc-angle per folder) plus a one-clip project that uses angle 1.

    Joshua confirmed this imports in Resolve 18.6 Studio on macOS Monterey. The stacked
    timeline is still the main file. The extra file keeps the name ``*_multicam_experimental.fcpxml``.
    """
    fd = 1 / plan.fps
    total = plan.duration_frames
    ids = _Ids()
    root = ET.Element("fcpxml", version=FCPXML_VERSION)
    res, seq_fmt, assets = _resources(plan, root, ids)
    bars_ref = _add_bars_resource(res, ids, plan, seq_fmt, bars) if bars is not None else None
    lib = ET.SubElement(root, "library", location=library_location(plan.root))
    mc_id = ids()
    media = ET.SubElement(res, "media", id=mc_id, name=f"{name} Multicam")
    mc = ET.SubElement(media, "multicam", format=seq_fmt, tcStart="0s", tcFormat=_tcf(plan))
    ang_id = {}
    from bars import lane_spans
    for k, a in enumerate(plan.angles, start=1):
        ang_id[a.number] = f"angle{k}"
        el = ET.SubElement(mc, "mc-angle", name=a.name, angleID=ang_id[a.number])
        label = bars_name(k, a.name) if bars is not None else ""
        for span in lane_spans([x for x in a.clips if x.status == "placed"], total):
            if span.clip is not None:
                _clip_el(el, span.clip, assets, seq_fmt, plan, span.start * fd, None)
            elif bars is not None:
                for off, dur in _bars_pieces(span.start, span.dur, bars):
                    _filler_el(el, plan, seq_fmt, bars_ref, label, off * fd, dur * fd, None, bars)
            else:
                ET.SubElement(el, "gap", name="Gap", offset=fmt_time(span.start * fd), start="0s",
                              duration=fmt_time(span.dur * fd))
    ev = ET.SubElement(lib, "event", name=name)
    proj = ET.SubElement(ev, "project", name=f"{name} (multicam clip)")
    seq = ET.SubElement(proj, "sequence", format=seq_fmt, duration=fmt_time(total * fd), tcStart="0s",
                        tcFormat=_tcf(plan), audioLayout="stereo", audioRate="48k")
    spine = ET.SubElement(seq, "spine")
    mcc = ET.SubElement(spine, "mc-clip", ref=mc_id, name=f"{name} Multicam", offset="0s", start="0s",
                        duration=fmt_time(total * fd))
    ET.SubElement(mcc, "mc-source", angleID=ang_id[plan.angles[0].number], srcEnable="all")
    _attach_sync_metadata(seq, plan)
    return _finish(root)


def have_dtd_validator() -> bool:
    if shutil.which("xmllint"):
        return True
    try:
        import lxml.etree  # noqa: F401
        return True
    except ImportError:
        return False


def validate_dtd(xml_path: Path, dtd: Path) -> List[str]:
    """Validate against the FCPXML DTD with xmllint (ships with macOS) or, failing that, lxml.
    Returns error lines; an empty list means valid. A skipped check returns one line starting 'skipped'."""
    if shutil.which("xmllint"):
        r = subprocess.run(["xmllint", "--noout", "--dtdvalid", str(dtd), str(xml_path)], capture_output=True, text=True)
        return [] if r.returncode == 0 else r.stderr.strip().splitlines()[:10]
    try:
        from lxml import etree
    except ImportError:
        return ["skipped DTD validation (neither xmllint nor lxml is available)"]
    d = etree.DTD(str(dtd))
    doc = etree.parse(str(xml_path))
    return [] if d.validate(doc) else [str(e) for e in d.error_log.filter_from_errors()][:10]


# ============================================================================ reports

def report_rows(plan: Plan) -> List[dict]:
    rows = []
    fps = float(plan.fps)
    for a_idx, a in enumerate(plan.angles, start=1):
        for c in a.clips:
            rows.append({
                "angle": a_idx, "folder_number": a.number, "folder": a.name, "file": c.path.name,
                "status": c.status,
                "position_s": "" if c.position is None else f"{c.position:.3f}",
                "timeline_offset_s": "" if c.offset_frames is None else f"{c.offset_frames / fps:.3f}",
                "timeline_offset_frames": "" if c.offset_frames is None else c.offset_frames,
                "confidence": ("LOW" if c.low_conf else "ok") if c.status == "placed" and not c.method.startswith("reference") and c.method != "manual" else "",
                "confidence_psr": "" if (c.psr is None and c.best_psr is None) else f"{(c.psr if c.psr is not None else c.best_psr):.1f}",
                "probes_ok": f"{c.probes_ok}/{c.probes_total}" if c.probes_total else "",
                "drift_ms": "" if c.drift_ms is None else f"{c.drift_ms:.0f}",
                "method": c.method, "duration_s": f"{c.duration:.2f}", "fps": fps_label(c.fps) if c.fps else "",
                "audio": "yes" if c.has_audio else "NO", "note": "; ".join(c.notes),
            })
    return rows


def summary_text(plan: Plan, written: Optional[List[Path]] = None, dry: bool = False) -> str:
    L = []
    angs = [(a.number, a.name) for a in plan.angles]
    L.append(f"multicam_sync {__version__}: {plan.root}")
    L.append(f"Timeline: {fps_label(plan.fps)} fps, {plan.width}x{plan.height}, {plan.duration_frames} frames "
             f"({plan.duration_frames / float(plan.fps):.1f}s). Reference: angle {plan.opts.ref} "
             f"({next(a.name for a in plan.angles if a.number == plan.opts.ref)}), clips placed by {plan.ref_method}.")
    L.append("")
    L.append("Angle map (folder number -> multicam angle -> V track):")
    n = len(plan.angles)
    for k, a in enumerate(plan.angles):
        v = (n - k) if plan.opts.reverse_lanes else (k + 1)
        placed = sum(1 for c in a.clips if c.status == "placed")
        L.append(f"  folder {a.number:>2}  angle {k + 1:>2}  V{v:<2} {'(REF) ' if a.number == plan.opts.ref else '      '}"
                 f"{a.name}: {placed}/{len(a.clips)} clips placed")
    L.append("")
    L.append(grid_text(angs))
    L.append("")
    L.append("Clips (position = seconds on the reference timeline; PSR = sync confidence, higher is better):")
    for a in plan.angles:
        for c in a.clips:
            tag = {"placed": "OK  ", "flagged": "FLAG", "skipped": "SKIP"}.get(c.status, c.status)
            if c.status == "placed" and c.low_conf:
                tag = "LOW "
            pos = "      -" if c.position is None else f"{c.position:>9.3f}"
            psr = "   -" if (c.psr is None and c.best_psr is None) else f"{(c.psr if c.psr is not None else c.best_psr):>5.1f}"
            L.append(f"  [{tag}] {c.rel:<48} pos {pos}s  PSR {psr}  {c.method}")
            for note in c.notes:
                L.append(f"           -> {note}")
    flagged = [c for c in plan.clips if c.status in ("flagged", "skipped")]
    low = [c for c in plan.clips if c.status == "placed" and c.low_conf]
    L.append("")
    L.append(f"{len(plan.placed())} clip(s) placed ({len(low)} of them LOW confidence: check those in Resolve), "
             f"{len(flagged)} left out.")
    if flagged:
        L.append("")
        L.append(f"{len(flagged)} clip(s) are NOT in the timeline. Fix with the overrides file "
                 "(--overrides, see README) or lower --min-psr if you trust them.")
    if plan.warnings:
        L.append("")
        L.append("Warnings:")
        L += [f"  - {w}" for w in plan.warnings]
    L.append("")
    if dry:
        L.append("Dry run: nothing was written.")
    elif written:
        L.append("Wrote:")
        L += [f"  {p}" for p in written]
        L.append("")
        L.append("In Resolve 18.6: File > Import > Timeline > Import AAF, EDL, XML, FCPXML, DRT, ADL, OTIO... and pick the "
                 ".fcpxml; duplicate that timeline; right-click the duplicate in the Media Pool > Convert Compound Clips "
                 "(Timelines) to Multicam Clips.  Verify that folder 1 became Angle 1 (see README).")
    return "\n".join(L)


def nominal_fps(fps: Fraction) -> int:
    """Frame count modulus for non-drop timecode: 24 for 23.976, 30 for 29.97."""
    return max(1, int(round(float(fps))))


def format_timecode(frames: int, fps: Fraction) -> str:
    """Non-drop HH:MM:SS:FF. A negative frame count is a leading minus, never clamped to zero.

    The frame field counts 0 .. nominal-1 at the rounded timeline rate, which is how an editor's
    non-drop timecode counts frames (29.97 uses 30 frame numbers per timecode second).
    """
    nominal = nominal_fps(fps)
    sign = "-" if frames < 0 else ""
    n = abs(int(frames))
    ff = n % nominal
    sec = n // nominal
    ss = sec % 60
    mm = (sec // 60) % 60
    hh = sec // 3600
    return f"{sign}{hh:02d}:{mm:02d}:{ss:02d}:{ff:02d}"


def parse_timecode(text: str, fps: Fraction) -> int:
    """'HH:MM:SS:FF' -> frame count at the timeline's nominal rate. The start-TC field is never negative."""
    m = re.fullmatch(r"(\d{2}):(\d{2}):(\d{2}):(\d{2})", text.strip())
    if not m:
        raise ToolError(f"timecode must look like 00:00:00:00 or 01:00:00:00, not {text!r}")
    hh, mm, ss, ff = (int(x) for x in m.groups())
    nominal = nominal_fps(fps)
    if mm >= 60 or ss >= 60 or ff >= nominal:
        raise ToolError(f"timecode {text!r} is not valid at {fps_label(fps)} fps")
    return ((hh * 60 + mm) * 60 + ss) * nominal + ff


def clip_status_label(c: Clip) -> str:
    """OK, LOW, FLAG, SKIP, or loaded. LOW is placed but weak; FLAG is left out; SKIP could not be read.

    ``loaded`` is a clip read back from an old FCPXML that had no sync sidecar, so its PSR is unknown.
    """
    if c.method == "loaded":
        return "loaded"
    if c.status == "placed" and c.low_conf:
        return "LOW"
    if c.status == "placed":
        return "OK"
    if c.status == "skipped":
        return "SKIP"
    return "FLAG"


@dataclass
class ClipResult:
    """One row of the sync report, for the GUI table and for tests. Plain values, no numpy."""
    angle: int
    folder_number: int
    folder: str
    file: str
    rel: str
    status: str
    position_s: Optional[float]
    timecode: str
    psr: Optional[float]
    probes_ok: int
    probes_total: int
    drift_ms: Optional[float]
    notes: str
    method: str
    path: str


def clip_results(plan: Plan) -> List[ClipResult]:
    """Structured per-clip results. `timecode` is where the clip sits on the written timeline (always >= 0,
    because the timeline starts at the earliest clip). `position_s` is the reference-timeline second used
    by the overrides file."""
    rows: List[ClipResult] = []
    for a_idx, a in enumerate(plan.angles, start=1):
        for c in a.clips:
            psr = c.psr if c.psr is not None else c.best_psr
            rows.append(ClipResult(
                angle=a_idx, folder_number=a.number, folder=a.name, file=c.path.name, rel=c.rel,
                status=clip_status_label(c), position_s=c.position,
                timecode="" if c.offset_frames is None else format_timecode(c.offset_frames, plan.fps),
                psr=psr, probes_ok=c.probes_ok, probes_total=c.probes_total, drift_ms=c.drift_ms,
                notes="; ".join(c.notes), method=c.method, path=str(c.path),
            ))
    return rows


def upsert_override(path: Path, key: str, *, position: Optional[float] = None, exclude: bool = False) -> None:
    """Add or replace one entry in a JSON or CSV overrides file, creating the file if needed.

    `key` is "folder/file" (or a bare file name). CSV is used when the suffix is .csv; everything else
    is JSON, which is what the examples and the GUI write. An exclusion replaces a position and the
    other way around.
    """
    if not exclude and position is None:
        raise ToolError("an override needs a position in seconds, or exclude")
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.suffix.lower() == ".csv":
        rows: List[dict] = []
        if path.exists() and path.stat().st_size:
            with path.open(newline="", encoding="utf-8-sig") as fh:
                rows = list(csv.DictReader(fh))
        new = {
            "file": key,
            "position_s": "" if exclude else f"{float(position):.3f}",
            "exclude": "true" if exclude else "",
        }
        out = [new if (row.get("file") or "").strip() == key else {
            "file": row.get("file", ""),
            "position_s": row.get("position_s", ""),
            "exclude": row.get("exclude", ""),
        } for row in rows]
        if not any((row.get("file") or "").strip() == key for row in rows):
            out.append(new)
        with path.open("w", newline="", encoding="utf-8") as fh:
            w = csv.DictWriter(fh, fieldnames=["file", "position_s", "exclude"])
            w.writeheader()
            w.writerows(out)
        return
    data: dict = {}
    if path.exists() and path.stat().st_size:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ToolError(f"{path} is not a JSON object of overrides")
    data[key] = {"exclude": True} if exclude else float(position)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


@dataclass
class RunResult:
    """What a GUI (or the CLI) gets back from one sync: the plan, the files written, and one row per clip."""
    plan: Plan
    written: List[Path]
    summary: str
    rows: List[ClipResult]
    dry_run: bool
    fcpxml: Optional[Path] = None
    report_txt: Optional[Path] = None
    report_csv: Optional[Path] = None
    probes_txt: Optional[Path] = None
    multiview_path: Optional[Path] = None


def _release_audio(plan: Plan) -> None:
    """Drop decoded audio. The report is already computed; ffmpeg reads the picture files itself."""
    for c in plan.clips:
        c.audio = None


def _bars_for_plan(plan: Plan, out: Path, mode: str):
    """Build the BarsFill for this timeline, creating the ProRes master in clip mode."""
    from bars import BarsFill, ensure_bars_media
    if mode == "generator":
        return BarsFill(mode="generator", frames=max(1, plan.duration_frames)), None
    path, frames = ensure_bars_media(out.parent / "_multicam_sync", plan.width, plan.height, plan.fps)
    return BarsFill(mode="clip", path=path, frames=frames), path


def _rewrite_empty_angle_warnings(plan: Plan) -> None:
    """Bars occupy an otherwise empty lane, so Resolve is not asked to drop that angle."""
    plan.warnings = [
        (w.split(";")[0] + "; SMPTE bars fill that lane, so the angle number stays put.")
        if "NO clips in the timeline" in w else w
        for w in plan.warnings
    ]


def run_sync(root: Path, opts: Options, *, output: Optional[Path] = None, dry_run: bool = False,
             experimental: bool = False, dtd: Optional[Path] = None, debug_probes: bool = False,
             multiview=None, fill_bars: bool = False, bars_mode: str = "clip",
             preview_timeline: bool = False, preview_layout=None, tc_start: str = "00:00:00:00",
             progress=log, cancel=None) -> RunResult:
    """Analyse, then write. The stacked FCPXML is always the main file."""
    root = Path(root)
    plan = analyze(root, opts, progress=progress, cancel=cancel)
    _release_audio(plan)
    out = output or Path(f"{root.resolve().name}.fcpxml")
    return publish_plan(
        plan, output=out, dry_run=dry_run, experimental=experimental, dtd=dtd, debug_probes=debug_probes,
        multiview=multiview, fill_bars=fill_bars, bars_mode=bars_mode, preview_timeline=preview_timeline,
        preview_layout=preview_layout, tc_start=tc_start, progress=progress, cancel=cancel,
    )


def publish_plan(plan: Plan, *, output: Path, name: Optional[str] = None, dry_run: bool = False,
                 experimental: bool = False, dtd: Optional[Path] = None, debug_probes: bool = False,
                 multiview=None, fill_bars: bool = False, bars_mode: str = "clip",
                 preview_timeline: bool = False, preview_layout=None, tc_start: str = "00:00:00:00",
                 progress=log, cancel=None) -> RunResult:
    """Write a plan that already exists. Used by a fresh sync and by --revise. Does not run audio sync."""
    from revise import stamp_plan, write_sidecar
    output = Path(output)
    name = name or output.stem
    plan.fill_bars = bool(fill_bars)
    plan.bars_mode = bars_mode or "clip"
    plan.multicam_clip = bool(experimental)
    plan.preview_timeline = bool(preview_timeline)
    if fill_bars:
        _rewrite_empty_angle_warnings(plan)
    elif any("SMPTE bars fill that lane" in w for w in plan.warnings):
        plan.warnings = [
            (w.split(";")[0] + "; its track will be empty, so Resolve may renumber the later angles.")
            if "SMPTE bars fill that lane" in w else w
            for w in plan.warnings
        ]
    written: List[Path] = []
    fcpxml = report_txt = report_csv = probes_txt = mv_path = None
    guide = ""
    if not dry_run:
        output.parent.mkdir(parents=True, exist_ok=True)
        stamp_plan(plan, name)
        _emit_progress(progress, f"Writing {output.name}", 0.96)
        bars = None
        if fill_bars:
            _emit_progress(progress, "Preparing SMPTE bars", 0.94)
            bars, bars_path = _bars_for_plan(plan, output, bars_mode)
            if bars_path is not None:
                written.append(bars_path)
        output.write_bytes(build_fcpxml(plan, name, bars=bars))
        written.append(output)
        fcpxml = output
        side = output.with_name(f"{name}.mcsync.json")
        write_sidecar(side, plan)
        written.append(side)
        if experimental:
            mc = output.with_name(f"{output.stem}_multicam_experimental.fcpxml")
            mc.write_bytes(build_multicam_fcpxml(plan, name, bars=bars))
            written.append(mc)
        if preview_timeline:
            from preview_timeline import write_preview
            _emit_progress(progress, "Writing Multicam-Preview timeline", 0.97)
            preview_path = output.with_name(f"{output.stem}_multicam_preview.fcpxml")
            preview_files, guide = write_preview(
                plan, preview_path, bars=bars, layout=preview_layout, tc_start=tc_start,
            )
            written.extend(preview_files)
        if dtd:
            for p in list(written):
                if p.suffix.lower() != ".fcpxml":
                    continue
                errs = validate_dtd(p, dtd)
                if errs:
                    plan.warnings.append(f"DTD check of {p.name}: " + " | ".join(errs))
        csv_path = output.with_name(f"{output.stem}_sync_report.csv")
        rows_raw = report_rows(plan)
        with csv_path.open("w", newline="", encoding="utf-8") as fh:
            w = csv.DictWriter(fh, fieldnames=list(rows_raw[0].keys()))
            w.writeheader()
            w.writerows(rows_raw)
        written.append(csv_path)
        report_csv = csv_path
        txt_path = output.with_name(f"{output.stem}_sync_report.txt")
        written.append(txt_path)
        report_txt = txt_path
        txt_path.write_text(summary_text(plan, written), encoding="utf-8")
    if debug_probes:
        dbg = output.with_name(f"{name}_probes.txt")
        dbg.parent.mkdir(parents=True, exist_ok=True)
        dbg.write_text("\n".join(plan.debug) + "\n", encoding="utf-8")
        written.append(dbg)
        probes_txt = dbg
    if multiview is not None and not dry_run:
        from multiview import render_multiview
        if fcpxml is None:
            raise ToolError("multiview needs a written timeline")
        mv_out = multiview.output
        if mv_out is None:
            suffix = "_multiview_preview.mp4" if multiview.preview else "_multiview.mp4"
            mv_out = fcpxml.with_name(fcpxml.stem + suffix)
        _emit_progress(progress, f"Rendering multiview {mv_out.name}", 0.97)

        def mv_progress(message, fraction=None):
            # The multiview fraction is the render's own 0..1. Show it past the sync.
            overall = None if fraction is None else 0.97 + 0.03 * max(0.0, min(1.0, fraction))
            _emit_progress(progress, message, overall)

        mv_path = render_multiview(plan, multiview, mv_out, progress=mv_progress, cancel=cancel)
        written.append(mv_path)
        if report_txt is not None:
            report_txt.write_text(summary_text(plan, written), encoding="utf-8")
    elif multiview is not None and dry_run:
        plan.warnings.append("multiview was not rendered because this is a dry run")
    summary = summary_text(plan, written, dry=dry_run)
    if guide:
        summary = summary + "\n" + guide + "\n"
        if report_txt is not None:
            report_txt.write_text(summary, encoding="utf-8")
    return RunResult(plan, written, summary, clip_results(plan), dry_run, fcpxml, report_txt, report_csv,
                     probes_txt, mv_path)


# ============================================================================ CLI

def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="multicam_sync.py", description="Sync numbered camera folders by audio and write an FCPXML timeline "
        "for DaVinci Resolve (stacked angles you convert to a multicam clip).",
        epilog="Example: python3 multicam_sync.py /path/to/gig --ref 5 -o gig.fcpxml")
    ap.add_argument("root", nargs="?", type=Path,
                    help="parent folder of the numbered angle folders. With --revise, this folder relinks media that moved.")
    ap.add_argument("--ref", type=int, help="folder number of the reference angle (required for a new sync)")
    ap.add_argument("--revise", type=Path, help="rewrite this FCPXML with new settings and do not run audio sync again")
    ap.add_argument("--revise-in-place", action="store_true",
                    help="with --revise, overwrite that file. The default is a new <name>_revN.fcpxml")
    ap.add_argument("--name", help="timeline title. The default is the output file name")
    ap.add_argument("-o", "--output", type=Path, help="output .fcpxml (default: ./<root name>.fcpxml)")
    ap.add_argument("--dry-run", action="store_true", help="analyse and print the angle map, grid and sync results; write nothing")
    ap.add_argument("--fps", help="force the timeline frame rate (e.g. 29.97); default: detected from the reference")
    ap.add_argument("--overrides", type=Path, help="JSON or CSV of manual positions / exclusions (see README)")
    ap.add_argument("--ref-placement", choices=["auto", "timecode", "creation", "sequential"], default="auto",
                    help="how to lay out multiple reference clips (default auto: timecode, creation_time, then back-to-back; "
                         "gaps are also corrected from audio when another angle's clip spans two reference clips)")
    ap.add_argument("--min-psr", type=float, default=8.0, help="minimum sync confidence (peak-to-sidelobe ratio); default 8")
    ap.add_argument("--low-conf-psr", type=float, default=12.0,
                    help="clips placed with a best PSR below this (or a single supporting slice) are marked LOW confidence; default 12")
    ap.add_argument("--probe-spacing", type=float, default=300.0,
                    help="seconds between the extra verification slices along long clips; default 300")
    ap.add_argument("--no-order-check", action="store_true",
                    help="do not require each camera's clips to be in file-name order without overlaps")
    ap.add_argument("--debug-probes", action="store_true",
                    help="write <output name>_probes.txt: every slice's match, implied timeline position and PSR (send it when sync looks wrong)")
    ap.add_argument("--probe-seconds", type=float, default=30.0, help="length of the audio slices that are matched; default 30")
    ap.add_argument("--min-overlap", type=float, default=3.0, help="minimum seconds of overlap with the reference; default 3")
    ap.add_argument("--rate", type=int, default=4000, help="analysis sample rate in Hz; default 4000")
    ap.add_argument("--reverse-lanes", action=argparse.BooleanOptionalAction, default=False,
                    help="put angle 1 on the TOP video track instead of V1. --no-reverse-lanes puts it back on V1. "
                         "On --revise, leaving this out keeps the file's lane order.")
    ap.add_argument("--multicam-clip", action=argparse.BooleanOptionalAction, default=False,
                    help="also write a Multicam clip (direct) FCPXML. Verified in Resolve 18.6 Studio on macOS Monterey. "
                         "The stacked timeline stays the main file. The extra file is named <name>_multicam_experimental.fcpxml.")
    ap.add_argument("--experimental-multicam", action="store_true",
                    help="alias of --multicam-clip, kept so older commands still work")
    ap.add_argument("--preview-timeline", action=argparse.BooleanOptionalAction, default=False,
                    help="also write <name>_multicam_preview.fcpxml, an editable grid matching the Multiview layout. "
                         "The stacked timeline stays the main file. On --revise, leaving this out keeps the saved choice.")
    ap.add_argument("--dtd", type=Path, help="FCPXMLv1_8.dtd: validate the output with xmllint")
    ap.add_argument("--cache-dir", type=Path, default=Path.home() / ".cache" / "multicam-folder-sync",
                    help="where extracted audio is cached between runs (default ~/.cache/multicam-folder-sync)")
    ap.add_argument("--no-cache", action="store_true", help="do not cache extracted audio")
    ap.add_argument("--jobs", type=int, default=min(4, os.cpu_count() or 2), help="parallel ffmpeg/ffprobe jobs")
    ap.add_argument("--multiview", action="store_true",
                    help="after sync, also render one synced grid video (ATEM-style labels, reference audio)")
    ap.add_argument("--multiview-preview", action="store_true",
                    help="with --multiview: half-resolution preview instead of the full frame")
    ap.add_argument("--multiview-output", type=Path, help="multiview mp4 path (default: next to the fcpxml)")
    ap.add_argument("--layout", type=Path, help="JSON layout preset for the multiview (default: presets/three-ribbon.json)")
    ap.add_argument("--header-pct", type=float, default=None, help="header band height as a percent of one tile (default from the preset)")
    ap.add_argument("--footer-pct", type=float, default=None, help="footer band height as a percent of one tile (default 0)")
    ap.add_argument("--overlay-text", default="", help="replace the preset's text item (default: leave the preset)")
    ap.add_argument("--overlay-vpos", choices=["top", "bottom"], default=None, help="move the text item to the header or footer")
    ap.add_argument("--overlay-hpos", choices=["left", "center", "right"], default=None, help="align the text item")
    ap.add_argument("--overlay-size", type=int, default=0, help="text size in pixels at the 1920-wide frame (0 keeps the preset)")
    ap.add_argument("--timecode", action="store_true", help="ensure the multiview has a timecode item")
    ap.add_argument("--tc-prefix", default="", help="optional text before the timecode digits (default: none)")
    ap.add_argument("--tc-start", default="00:00:00:00",
                    help="timecode shown on the first frame of the reference angle's first file (default 00:00:00:00)")
    ap.add_argument("--tc-vpos", choices=["top", "bottom"], default=None, help="move the timecode to the header or footer")
    ap.add_argument("--tc-hpos", choices=["left", "center", "right"], default=None, help="align the timecode")
    ap.add_argument("--fill-bars", action=argparse.BooleanOptionalAction, default=True,
                    help="fill empty stretches of every angle with SMPTE bars (default: on; --no-fill-bars to leave gaps)")
    ap.add_argument("--bars-mode", choices=["clip", "generator"], default="clip",
                    help="clip: a ProRes bars movie (default, reliable). generator: experimental FCP Color Bars effect")
    ap.add_argument("--version", action="version", version=__version__)
    return ap


def _multiview_from_args(args):
    """Build MultiviewOptions from CLI flags, or None when --multiview was not given."""
    extras = bool(args.overlay_text or args.timecode or args.multiview_preview or args.multiview_output
                  or args.layout or args.header_pct is not None or args.footer_pct is not None or args.tc_prefix)
    if extras and not args.multiview and not args.preview_timeline:
        raise ToolError("--layout, --overlay-text, --timecode, --multiview-preview and --multiview-output "
                        "require --multiview or --preview-timeline")
    if not args.multiview:
        return None
    from multiview import MultiviewOptions
    import mvlayout
    spec = mvlayout.load_preset(args.layout) if args.layout else mvlayout.default_spec()
    if args.header_pct is not None:
        spec.header_ratio = args.header_pct / 100.0
    if args.footer_pct is not None:
        spec.footer_ratio = args.footer_pct / 100.0
    return MultiviewOptions(
        preview=args.multiview_preview, overlay_text=args.overlay_text,
        overlay_vpos=args.overlay_vpos or "", overlay_hpos=args.overlay_hpos or "",
        overlay_size=args.overlay_size, timecode=args.timecode, tc_prefix=args.tc_prefix,
        tc_start=args.tc_start, tc_vpos=args.tc_vpos or "", tc_hpos=args.tc_hpos or "",
        output=args.multiview_output, layout=spec,
    )


def _explicit_flags(argv: List[str]) -> set:
    """Flags the user actually typed, so a revise does not apply argparse defaults."""
    found = set()
    for arg in argv:
        if arg in ("--fill-bars", "--no-fill-bars"):
            found.add("fill_bars")
        elif arg in ("--reverse-lanes", "--no-reverse-lanes"):
            found.add("reverse")
        elif arg == "--ref" or arg.startswith("--ref="):
            found.add("ref")
        elif arg == "--bars-mode" or arg.startswith("--bars-mode="):
            found.add("bars")
        elif arg in ("--multicam-clip", "--no-multicam-clip", "--experimental-multicam"):
            found.add("mc")
        elif arg in ("--preview-timeline", "--no-preview-timeline"):
            found.add("preview")
        elif arg == "--overrides" or arg.startswith("--overrides="):
            found.add("overrides")
    return found


def _layout_spec_from_args(args):
    """The multiview layout, when the user asked for a preview timeline or passed layout flags."""
    import mvlayout
    spec = mvlayout.load_preset(args.layout) if args.layout else mvlayout.default_spec()
    if args.header_pct is not None:
        spec.header_ratio = args.header_pct / 100.0
    if args.footer_pct is not None:
        spec.footer_ratio = args.footer_pct / 100.0
    if args.overlay_text:
        for item in spec.items:
            if item.kind == "text":
                item.text = args.overlay_text
                break
    if args.tc_prefix:
        for item in spec.items:
            if item.kind == "timecode":
                item.text = args.tc_prefix
                break
    return spec


def main(argv: Optional[List[str]] = None) -> int:
    raw = list(sys.argv[1:] if argv is None else argv)
    args = build_parser().parse_args(argv)
    explicit = _explicit_flags(raw)
    try:
        if not (1000 <= args.rate <= 16000):
            raise ToolError("--rate must be between 1000 and 16000 Hz")
        if not (5 <= args.probe_seconds <= 100):
            raise ToolError("--probe-seconds must be between 5 and 100")
        multicam = bool(args.multicam_clip or args.experimental_multicam)
        if args.revise:
            from revise import apply_overrides, load_timeline, next_revision_path
            plan, notes = load_timeline(args.revise, relink_root=args.root)
            for note in notes:
                print(note)
            if "reverse" in explicit:
                plan.opts.reverse_lanes = bool(args.reverse_lanes)
            if "ref" in explicit and args.ref is not None:
                plan.opts.ref = args.ref
            if "overrides" in explicit and args.overrides:
                apply_overrides(plan, load_overrides(args.overrides))
            fill = args.fill_bars if "fill_bars" in explicit else bool(getattr(plan, "fill_bars", True))
            bars_mode = args.bars_mode if "bars" in explicit else (getattr(plan, "bars_mode", None) or "clip")
            if "mc" not in explicit:
                multicam = bool(getattr(plan, "multicam_clip", False))
            preview = args.preview_timeline if "preview" in explicit else bool(getattr(plan, "preview_timeline", False))
            if args.output:
                out = args.output
            elif args.revise_in_place:
                out = Path(args.revise)
            else:
                out = next_revision_path(Path(args.revise))
            name = args.name or out.stem
            result = publish_plan(
                plan, output=out, name=name, dry_run=args.dry_run, experimental=multicam, dtd=args.dtd,
                debug_probes=args.debug_probes, multiview=_multiview_from_args(args), fill_bars=fill,
                bars_mode=bars_mode, preview_timeline=preview,
                preview_layout=_layout_spec_from_args(args) if preview else None,
                tc_start=args.tc_start,
            )
            print(result.summary)
            return 0
        if args.root is None:
            raise ToolError("Give the gig folder, or --revise an existing .fcpxml.")
        if args.ref is None:
            raise ToolError("--ref is required (the folder number of the reference angle).")
        opts = Options(ref=args.ref, fps=parse_fps_arg(args.fps) if args.fps else None, rate=args.rate,
                       probe_s=args.probe_seconds, probe_spacing_s=args.probe_spacing, min_psr=args.min_psr,
                       low_conf_psr=args.low_conf_psr, order_check=not args.no_order_check, debug=args.debug_probes,
                       min_overlap_s=args.min_overlap,
                       ref_placement=args.ref_placement, overrides=args.overrides,
                       cache_dir=None if args.no_cache else args.cache_dir, jobs=args.jobs,
                       reverse_lanes=args.reverse_lanes)
        result = run_sync(args.root, opts, output=args.output, dry_run=args.dry_run,
                          experimental=multicam, dtd=args.dtd, debug_probes=args.debug_probes,
                          multiview=_multiview_from_args(args), fill_bars=args.fill_bars, bars_mode=args.bars_mode,
                          preview_timeline=args.preview_timeline,
                          preview_layout=_layout_spec_from_args(args) if args.preview_timeline else None,
                          tc_start=args.tc_start)
        print(result.summary)
        if args.debug_probes and args.dry_run:
            print(f"Debug probe log written to {result.probes_txt}")
        return 0
    except Cancelled:
        print("Interrupted.", file=sys.stderr)
        return 130
    except ToolError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("Interrupted.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
