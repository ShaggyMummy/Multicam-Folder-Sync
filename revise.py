#!/usr/bin/env python3
"""Reopen a timeline this tool wrote and rewrite it without running audio sync again.

The lossless copy is ``<name>.mcsync.json`` next to the FCPXML. The FCPXML itself only
carries a hash of that file, in sequence metadata, so it stays valid FCPXML 1.8.
A file from 0.2–0.5 has no sidecar: the clips are read back out of the XML, and PSR
is reported as unknown.
"""
from __future__ import annotations

import hashlib
import json
import re
from fractions import Fraction
from pathlib import Path
from typing import Dict, List, Optional, Tuple
from urllib.parse import unquote, urlparse
import xml.etree.ElementTree as ET

import multicam_sync as ms

_CLIP_FIELDS = (
    "angle", "index", "error", "width", "height", "duration", "has_audio", "audio_channels",
    "audio_rate", "audio_lead", "tc_frames", "tc_text", "tc_drop", "creation", "silent",
    "status", "position", "psr", "method", "probes_ok", "probes_total", "drift_ms", "notes",
    "best_psr", "low_conf", "reason", "offset_frames", "dur_frames",
)


def _plain(value):
    """JSON values only: no Path, Fraction, or numpy scalars."""
    if value is None or isinstance(value, (bool, str)):
        return value
    if isinstance(value, Fraction):
        return f"{value.numerator}/{value.denominator}"
    if isinstance(value, int):
        return int(value)
    if isinstance(value, float):
        return float(value)
    if isinstance(value, Path):
        return str(value)
    item = getattr(value, "item", None)
    if item is not None and type(value).__module__ == "numpy":
        return _plain(item())
    return value


def _frac(value) -> Optional[Fraction]:
    if value is None or value == "":
        return None
    return Fraction(value)


def canonical_bytes(payload: dict) -> bytes:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def plan_to_dict(plan: ms.Plan) -> dict:
    """The sync plan, without decoded audio and without the hash of this dict."""
    angles = []
    for angle in plan.angles:
        clips = []
        for clip in angle.clips:
            row = {
                "folder": str(clip.folder),
                "path": str(clip.path),
                "fps": _plain(clip.fps),
            }
            for name in _CLIP_FIELDS:
                value = getattr(clip, name)
                if name == "notes":
                    row[name] = list(value or [])
                else:
                    row[name] = _plain(value)
            clips.append(row)
        angles.append({"number": angle.number, "folder": str(angle.folder), "clips": clips})
    opts = plan.opts
    return {
        "version": ms.__version__,
        "timeline_name": getattr(plan, "timeline_name", ""),
        "recovered": getattr(plan, "recovered", "sync"),
        "root": str(plan.root),
        "fps": _plain(plan.fps),
        "width": plan.width,
        "height": plan.height,
        "drop": bool(plan.drop),
        "ref_method": plan.ref_method,
        "warnings": list(plan.warnings),
        "duration_frames": plan.duration_frames,
        "debug": list(plan.debug),
        # Kept so a 0.5/0.6 sidecar still loads. Writers ignore these and never emit bars.
        "fill_bars": bool(getattr(plan, "fill_bars", False)),
        "bars_mode": getattr(plan, "bars_mode", "clip") or "clip",
        "multicam_clip": bool(getattr(plan, "multicam_clip", False)),
        "preview_timeline": bool(getattr(plan, "preview_timeline", False)),
        "opts": {
            "ref": opts.ref,
            "fps": _plain(opts.fps),
            "rate": opts.rate,
            "probe_s": opts.probe_s,
            "probe_spacing_s": opts.probe_spacing_s,
            "min_psr": opts.min_psr,
            "low_conf_psr": opts.low_conf_psr,
            "min_overlap_s": opts.min_overlap_s,
            "ref_placement": opts.ref_placement,
            "overrides": str(opts.overrides) if opts.overrides else None,
            "cache_dir": str(opts.cache_dir) if opts.cache_dir else None,
            "jobs": opts.jobs,
            "reverse_lanes": bool(opts.reverse_lanes),
            "order_check": bool(opts.order_check),
            "debug": bool(opts.debug),
        },
        "angles": angles,
    }


def plan_from_dict(data: dict) -> ms.Plan:
    opts_d = data.get("opts") or {}
    opts = ms.Options(
        ref=int(opts_d.get("ref") or 1),
        fps=_frac(opts_d.get("fps")),
        rate=int(opts_d.get("rate") or 4000),
        probe_s=float(opts_d.get("probe_s") or 30.0),
        probe_spacing_s=float(opts_d.get("probe_spacing_s") or 300.0),
        min_psr=float(opts_d.get("min_psr") or 8.0),
        low_conf_psr=float(opts_d.get("low_conf_psr") or 12.0),
        min_overlap_s=float(opts_d.get("min_overlap_s") or 3.0),
        ref_placement=opts_d.get("ref_placement") or "auto",
        overrides=Path(opts_d["overrides"]) if opts_d.get("overrides") else None,
        cache_dir=Path(opts_d["cache_dir"]) if opts_d.get("cache_dir") else None,
        jobs=int(opts_d.get("jobs") or 4),
        reverse_lanes=bool(opts_d.get("reverse_lanes")),
        order_check=bool(opts_d.get("order_check", True)),
        debug=bool(opts_d.get("debug")),
    )
    angles = []
    for raw in data.get("angles") or []:
        clips = []
        for row in raw.get("clips") or []:
            clip = ms.Clip(
                angle=int(row.get("angle") or raw.get("number") or 0),
                folder=Path(row.get("folder") or raw.get("folder") or ""),
                path=Path(row["path"]),
            )
            for name in _CLIP_FIELDS:
                if name not in row or name == "angle":
                    continue
                setattr(clip, name, row[name])
            clip.fps = _frac(row.get("fps"))
            clip.notes = list(row.get("notes") or [])
            clips.append(clip)
        angles.append(ms.Angle(int(raw["number"]), Path(raw["folder"]), clips))
    plan = ms.Plan(
        root=Path(data.get("root") or "."),
        angles=angles,
        opts=opts,
        fps=_frac(data.get("fps")) or Fraction(30000, 1001),
        width=int(data.get("width") or 0),
        height=int(data.get("height") or 0),
        drop=bool(data.get("drop")),
        ref_method=data.get("ref_method") or "",
        warnings=list(data.get("warnings") or []),
        duration_frames=int(data.get("duration_frames") or 0),
        debug=list(data.get("debug") or []),
    )
    plan.timeline_name = data.get("timeline_name") or ""
    plan.recovered = data.get("recovered") or "sidecar"
    plan.fill_bars = bool(data.get("fill_bars"))
    plan.bars_mode = data.get("bars_mode") or "clip"
    plan.multicam_clip = bool(data.get("multicam_clip"))
    plan.preview_timeline = bool(data.get("preview_timeline"))
    plan.load_notes = []
    return plan


def stamp_plan(plan: ms.Plan, timeline_name: str) -> str:
    """Set the sidecar name and the sha256 of the plan dict. The hash is not inside the dict."""
    plan.timeline_name = timeline_name
    plan.mcsync_sidecar = f"{timeline_name}.mcsync.json"
    digest = hashlib.sha256(canonical_bytes(plan_to_dict(plan))).hexdigest()
    plan.mcsync_sha256 = digest
    return digest


def write_sidecar(path: Path, plan: ms.Plan) -> None:
    payload = plan_to_dict(plan)
    doc = {
        "tool": "multicam-folder-sync",
        "version": ms.__version__,
        "sha256": getattr(plan, "mcsync_sha256", None) or hashlib.sha256(canonical_bytes(payload)).hexdigest(),
        "plan": payload,
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(doc, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def load_sidecar(path: Path) -> ms.Plan:
    try:
        doc = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ms.ToolError(f"Cannot read sync sidecar {path}: {exc}")
    if not isinstance(doc, dict) or not isinstance(doc.get("plan"), dict):
        raise ms.ToolError(f"{path} is not a multicam-folder-sync sidecar.")
    plan = plan_from_dict(doc["plan"])
    expect = doc.get("sha256")
    got = hashlib.sha256(canonical_bytes(doc["plan"])).hexdigest()
    plan.load_notes = []
    if expect and expect != got:
        plan.load_notes.append(f"{path.name} was edited after it was written; using it anyway.")
    plan.recovered = "sidecar"
    return plan


def next_revision_path(path: Path) -> Path:
    """``gig.fcpxml`` -> ``gig_rev2.fcpxml``, then ``gig_rev3`` when that name is taken."""
    path = Path(path)
    match = re.fullmatch(r"(.*)_rev(\d+)", path.stem)
    base = match.group(1) if match else path.stem
    number = int(match.group(2)) + 1 if match else 2
    while True:
        candidate = path.with_name(f"{base}_rev{number}{path.suffix}")
        if not candidate.exists():
            return candidate
        number += 1


def _find_relink(root: Path, clip: ms.Clip) -> Optional[Path]:
    folder_name = clip.folder.name if isinstance(clip.folder, Path) else Path(str(clip.folder)).name
    direct = root / folder_name / clip.path.name
    if direct.is_file():
        return direct
    try:
        children = list(root.iterdir())
    except OSError:
        return None
    for folder in children:
        if folder.is_dir() and folder.name == folder_name:
            hit = folder / clip.path.name
            if hit.is_file():
                return hit
    return None


def relink(plan: ms.Plan, new_root: Path) -> int:
    """Point clips at ``new_root/<angle folder name>/<filename>``. Returns how many files were found."""
    new_root = Path(new_root)
    if not new_root.is_dir():
        raise ms.ToolError(f"Not a folder: {new_root}")
    found = 0
    for clip in plan.clips:
        hit = _find_relink(new_root, clip)
        if hit is None:
            continue
        clip.path = hit
        clip.folder = hit.parent
        found += 1
    for angle in plan.angles:
        if angle.clips and angle.clips[0].folder:
            angle.folder = Path(angle.clips[0].folder)
    parents = {angle.folder.parent for angle in plan.angles if angle.folder}
    if len(parents) == 1:
        plan.root = parents.pop()
    return found


def missing_media(plan: ms.Plan) -> List[ms.Clip]:
    return [c for c in plan.clips if not c.path.is_file()]


def reframe(plan: ms.Plan) -> ms.Plan:
    """Rebuild timeline frames from each clip's position. Safe to run on a plan that was already finalized."""
    for clip in plan.clips:
        clip.notes = [n for n in clip.notes if not str(n).startswith("tail trimmed ")]
    plan.warnings = [
        w for w in plan.warnings
        if "NO clips in the timeline" not in w and "trimmed in the timeline" not in w
    ]
    return ms.finalize(plan)


def apply_overrides(plan: ms.Plan, overrides: Dict[str, dict]) -> bool:
    """Apply a manual-position file. Reframe only when a placement actually changes."""
    changed = False
    for clip in plan.clips:
        entry = ms._match_override(overrides, clip)
        if not entry:
            continue
        if entry.get("exclude"):
            if clip.status != "flagged" or "excluded" not in (clip.method or ""):
                changed = True
            clip.status = "flagged"
            clip.method = "excluded by override"
            clip.low_conf = False
            clip.offset_frames = None
            if "excluded by override" not in clip.notes:
                clip.notes.append("excluded by override file")
            continue
        if "position" not in entry:
            continue
        new_pos = float(entry["position"])
        if clip.position is None or abs(float(clip.position) - new_pos) > 1e-6 or clip.status != "placed":
            changed = True
        clip.position = new_pos
        clip.status = "placed"
        clip.method = "manual"
        clip.low_conf = False
    if changed:
        reframe(plan)
    return changed


def merge_resync(plan: ms.Plan, fresh: ms.Plan, rels: set) -> int:
    """Copy a new audio sync onto the named clips and leave every other placement where it was."""
    by_rel = {c.rel: c for c in fresh.clips}
    fields = (
        "status", "position", "psr", "method", "probes_ok", "probes_total", "drift_ms",
        "best_psr", "low_conf", "reason", "offset_frames", "dur_frames", "error", "fps",
        "width", "height", "duration", "has_audio", "audio_channels", "audio_rate",
        "audio_lead", "tc_frames", "tc_text", "tc_drop", "creation", "silent",
    )
    updated = 0
    for clip in plan.clips:
        if clip.rel not in rels:
            continue
        src = by_rel.get(clip.rel)
        if src is None:
            continue
        for name in fields:
            setattr(clip, name, getattr(src, name))
        clip.notes = list(src.notes)
        updated += 1
    reframe(plan)
    return updated


def _parse_fcpx_time(text: Optional[str]) -> Fraction:
    raw = (text or "0s").strip()
    if raw.endswith("s"):
        raw = raw[:-1]
    if not raw:
        return Fraction(0)
    return Fraction(raw)


def _frames_of(when: Fraction, frame_duration: Fraction) -> int:
    quote = Fraction(when) / Fraction(frame_duration)
    if quote.denominator == 1:
        return int(quote)
    return int(round(float(quote)))


def _file_uri_path(src: str) -> Path:
    return Path(unquote(urlparse(src).path))


def _is_bars(element: ET.Element, assets: Dict[str, ET.Element]) -> bool:
    name = element.get("name") or ""
    if name.startswith("BARS - ") or name == "SMPTE Color Bars":
        return True
    asset = assets.get(element.get("ref") or "")
    return asset is not None and (asset.get("name") or "") == "SMPTE Color Bars"


def _parse_fcpxml(text: str) -> ET.Element:
    start = text.find("<fcpxml")
    if start < 0:
        raise ms.ToolError("This file has no <fcpxml> element.")
    try:
        return ET.fromstring(text[start:])
    except ET.ParseError as exc:
        raise ms.ToolError(f"Cannot read this FCPXML: {exc}")


def _embedded(root: ET.Element) -> Dict[str, str]:
    found = {}
    for md in root.iter("md"):
        key = md.get("key") or ""
        if key.startswith("com.multicam-folder-sync."):
            found[key.split(".")[-1]] = md.get("value") or ""
    return found


def _spine_clips(spine: ET.Element, assets: Dict[str, ET.Element], frame_duration: Fraction):
    """(element, timeline frames) for real footage. Bars are counted, not returned."""
    found: List[Tuple[ET.Element, int]] = []
    saw_clip = False
    saw_generator = False

    def walk(element: ET.Element, timeline_frames: int) -> None:
        nonlocal saw_clip, saw_generator
        for child in list(element):
            if child.tag not in ("asset-clip", "gap", "video"):
                continue
            if element.tag == "spine":
                frames = _frames_of(_parse_fcpx_time(child.get("offset")), frame_duration)
            else:
                parent_start = _parse_fcpx_time(element.get("start"))
                child_off = _parse_fcpx_time(child.get("offset"))
                frames = _frames_of(timeline_frames * frame_duration + (child_off - parent_start), frame_duration)
            if _is_bars(child, assets):
                if child.tag == "video":
                    saw_generator = True
                else:
                    saw_clip = True
            elif child.tag == "asset-clip":
                found.append((child, frames))
            walk(child, frames)

    walk(spine, 0)
    return found, saw_clip, saw_generator


def _plan_from_elements(items: List[Tuple[ET.Element, int, Optional[int]]], root_xml: ET.Element,
                        assets: Dict[str, ET.Element], formats: Dict[str, ET.Element],
                        frame_duration: Fraction, sequence: ET.Element, from_multicam: bool,
                        saw_clip: bool, saw_generator: bool) -> ms.Plan:
    if not items:
        raise ms.ToolError("This FCPXML has no camera clips to revise.")
    fps = 1 / frame_duration
    seq_fmt = formats.get(sequence.get("format") or "")
    width = int(seq_fmt.get("width") or 0) if seq_fmt is not None else 0
    height = int(seq_fmt.get("height") or 0) if seq_fmt is not None else 0
    by_folder: Dict[str, List[Tuple[ET.Element, int, Optional[int]]]] = {}
    warnings = [
        "No .mcsync.json sidecar, so this timeline was read from the FCPXML. "
        "PSR was not in the file. Positions are timeline seconds (the earliest clip is 0), "
        "not the reference-zero seconds an overrides file uses."
    ]
    if from_multicam:
        warnings.append("Opened a direct multicam clip. Angle order is the mc-angle order in the file.")
    else:
        warnings.append("Empty angles are not stored in the FCPXML, so only angles that had clips were recovered.")
    for element, frames, lane in items:
        asset = assets.get(element.get("ref") or "")
        if asset is None or not asset.get("src"):
            warnings.append(f"Skipped {element.get('name') or 'a clip'}: it has no media path.")
            continue
        path = _file_uri_path(asset.get("src"))
        by_folder.setdefault(str(path.parent), []).append((element, frames, lane))
    angles = []
    lane_of: Dict[int, int] = {}
    for folder_s, rows in by_folder.items():
        folder = Path(folder_s)
        match = re.match(r"^\s*(\d+)", folder.name)
        if match:
            number = int(match.group(1))
        else:
            number = 1000 + len(angles) + 1
            warnings.append(f"{folder.name!r} has no leading number; it was kept as angle {number}.")
        clips = []
        lanes = []
        for index, (element, frames, lane) in enumerate(sorted(rows, key=lambda row: (row[1], row[0].get("name") or ""))):
            asset = assets[element.get("ref")]
            dur = _frames_of(_parse_fcpx_time(element.get("duration")), frame_duration)
            start = _parse_fcpx_time(element.get("start"))
            tc_frames = None if start == 0 else _frames_of(start, frame_duration)
            clip = ms.Clip(angle=number, folder=folder, path=_file_uri_path(asset.get("src")), index=index)
            clip.fps = fps
            clip.width = width
            clip.height = height
            clip.duration = dur / float(fps) if fps else 0.0
            clip.has_audio = asset.get("hasAudio") == "1"
            clip.audio_channels = int(asset.get("audioChannels") or 0)
            rate = {"32k": 32000, "44.1k": 44100, "48k": 48000, "88.2k": 88200, "96k": 96000}.get(asset.get("audioRate") or "")
            clip.audio_rate = rate or 0
            clip.tc_frames = tc_frames
            clip.status = "placed"
            clip.method = "loaded"
            clip.position = frames / float(fps) if fps else 0.0
            clip.offset_frames = frames
            clip.dur_frames = max(1, dur)
            clip.notes = ["loaded from FCPXML; PSR unknown"]
            clips.append(clip)
            if lane is not None:
                lanes.append(lane)
        if lanes:
            lane_of[number] = max(set(lanes), key=lanes.count)
        angles.append(ms.Angle(number, folder, clips))
    angles.sort(key=lambda a: a.number)
    reverse = False
    if lane_of and not from_multicam:
        by_lane = sorted(angles, key=lambda a: lane_of.get(a.number, 0))
        by_num = list(angles)
        lane_numbers = [a.number for a in by_lane]
        num_numbers = [a.number for a in by_num]
        if lane_numbers == num_numbers:
            reverse = False
        elif lane_numbers == list(reversed(num_numbers)):
            reverse = True
            warnings.append("Lane order is reversed (the highest folder is on V1).")
        else:
            warnings.append("Lane order does not match folder order. Angles were kept in folder-number order.")
    ref = angles[0].number if angles else 1
    warnings.append(f"Reference angle was not in the file; the report uses folder {ref}.")
    end = max((c.offset_frames or 0) + (c.dur_frames or 0) for c in (c for a in angles for c in a.clips))
    seq_frames = _frames_of(_parse_fcpx_time(sequence.get("duration")), frame_duration)
    opts = ms.Options(ref=ref, reverse_lanes=reverse, cache_dir=None)
    parents = {a.folder.parent for a in angles}
    root = parents.pop() if len(parents) == 1 else Path("/")
    plan = ms.Plan(
        root=root, angles=angles, opts=opts, fps=fps, width=width, height=height,
        drop=(sequence.get("tcFormat") == "DF"), ref_method="loaded from FCPXML",
        warnings=warnings, duration_frames=max(seq_frames, end),
    )
    plan.recovered = "fcpxml"
    plan.fill_bars = False
    plan.bars_mode = "clip"
    if saw_clip or saw_generator:
        warnings.append(
            "Dropped SMPTE bars filler from this file. An angle that contained only bars is not here, "
            "so later angle numbers may shift. Re-sync from the gig folder if that empty angle must stay."
        )
    plan.multicam_clip = from_multicam
    plan.load_notes = []
    plan.timeline_name = ""
    return plan


def plan_from_fcpxml(path: Path) -> ms.Plan:
    root = _parse_fcpxml(Path(path).read_text(encoding="utf-8"))
    assets = {el.get("id"): el for el in root.iter("asset")}
    formats = {el.get("id"): el for el in root.iter("format")}
    sequence = root.find(".//sequence")
    if sequence is None:
        raise ms.ToolError("This FCPXML has no sequence.")
    fmt = formats.get(sequence.get("format") or "")
    if fmt is None or not fmt.get("frameDuration"):
        raise ms.ToolError("The sequence has no frame duration, so the timeline cannot be read back.")
    frame_duration = _parse_fcpx_time(fmt.get("frameDuration"))
    spine = root.find(".//spine")
    items: List[Tuple[ET.Element, int, Optional[int]]] = []
    saw_clip = saw_generator = False
    if spine is not None:
        found, saw_clip, saw_generator = _spine_clips(spine, assets, frame_duration)
        for element, frames in found:
            lane = int(element.get("lane") or 0)
            items.append((element, frames, lane))
    from_multicam = False
    if not items:
        from_multicam = True
        for angle_el in root.iter("mc-angle"):
            for element in angle_el.iter("asset-clip"):
                if _is_bars(element, assets):
                    saw_clip = True
                    continue
                frames = _frames_of(_parse_fcpx_time(element.get("offset")), frame_duration)
                items.append((element, frames, None))
        # iter() walks nested clips twice if a parent and child are both asset-clips. Keep the first of each element.
        seen = set()
        unique = []
        for row in items:
            if id(row[0]) in seen:
                continue
            seen.add(id(row[0]))
            unique.append(row)
        items = unique
        for element in root.iter("video"):
            if _is_bars(element, assets):
                saw_generator = True
    return _plan_from_elements(
        items, root, assets, formats, frame_duration, sequence, from_multicam, saw_clip, saw_generator,
    )


def load_timeline(path: Path, relink_root: Optional[Path] = None) -> Tuple[ms.Plan, List[str]]:
    """Sidecar first, otherwise the FCPXML. ``relink_root`` is a gig folder the media moved to."""
    path = Path(path)
    if not path.is_file():
        raise ms.ToolError(f"File not found: {path}")
    text = path.read_text(encoding="utf-8")
    try:
        xml_root = _parse_fcpxml(text)
    except ms.ToolError:
        xml_root = None
    meta = _embedded(xml_root) if xml_root is not None else {}
    sidecar = path.with_name(path.stem + ".mcsync.json")
    named = meta.get("sidecar")
    if not sidecar.is_file() and named:
        alt = path.with_name(named)
        if alt.is_file():
            sidecar = alt
    notes: List[str] = []
    if sidecar.is_file():
        plan = load_sidecar(sidecar)
        notes.extend(plan.load_notes)
        embedded = meta.get("sha256")
        file_hash = None
        try:
            file_hash = json.loads(sidecar.read_text(encoding="utf-8")).get("sha256")
        except (OSError, json.JSONDecodeError):
            file_hash = None
        if embedded and file_hash and embedded != file_hash:
            notes.append(
                "The FCPXML hash does not match the sidecar. Using the sidecar, which has the full sync plan."
            )
    else:
        plan = plan_from_fcpxml(path)
    if relink_root is not None:
        count = relink(plan, relink_root)
        notes.append(f"Relinked {count} clip(s) under {relink_root}.")
    missing = missing_media(plan)
    if missing:
        sample = ", ".join(c.rel for c in missing[:5])
        extra = "" if len(missing) <= 5 else f" (+{len(missing) - 5} more)"
        notes.append(
            f"{len(missing)} clip(s) are not at the saved path ({sample}{extra}). "
            "Choose the gig folder they moved to. Folders match by name and files by name."
        )
    plan.load_notes = notes
    return plan, notes
