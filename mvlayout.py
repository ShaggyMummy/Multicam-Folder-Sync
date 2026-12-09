"""Geometry of the multiview picture.

One function, compute_layout(), is the only place that decides pixel sizes.
The on-screen preview and the ffmpeg filter graph both consume its result, so a
header that is 80 px tall in the preview is 80 px tall in the file.

The grid is a square of 16:9 tiles (3x3 up to 9 angles, 4x4 for 10-16). A header
band, and an optional footer band, are added above and below that grid, so the
output is taller than 16:9. Full size is a 1920-wide grid; preview is exactly
half of that, including the bands.

Text items are not hard-coded. A preset is a list of items (plain text, a date,
or the one running timecode) with their own wording, font size, color, and
position. The timecode item's text is an optional prefix in front of the digits;
the shipped preset leaves that prefix empty.
"""
from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, field
from datetime import date
from pathlib import Path
from typing import List, Optional, Sequence

FULL_GRID_WIDTH = 1920
PREVIEW_GRID_WIDTH = 960

DATE_FORMATS = ("M-D-YY", "MM-DD-YY", "M/D/YY", "YYYY-MM-DD", "D-M-YY")
ZONES = ("header", "footer", "grid")
ALIGNS = ("left", "center", "right")

# A date written in a folder name: 10-23-26, 12/7/26, 2026-10-23.
_FOLDER_DATE = re.compile(
    r"(?P<y4>\d{4})-(?P<m4>\d{1,2})-(?P<d4>\d{1,2})"
    r"|(?P<m>\d{1,2})[-/](?P<d>\d{1,2})[-/](?P<y>\d{2,4})"
)


@dataclass
class OverlayItem:
    """One burn. `text` is the words, or the optional prefix in front of a timecode."""
    kind: str = "text"             # text | date | timecode
    text: str = ""
    date_format: str = "M-D-YY"
    date_source: str = "folder"    # folder | today
    zone: str = "header"           # header | footer | grid
    align: str = "left"            # left | center | right
    x: int = 0                     # extra pixels at the 1920-wide size
    y: int = 0
    font_size: int = 36            # pixels at the 1920-wide size
    color: str = "#ffffff"
    box: bool = False
    font_family: str = ""          # empty: use the layout font


@dataclass
class TileLabelStyle:
    """The small name drawn on each camera tile. Authored at the 1920-wide size.

    ``numbered`` is the old "1  Folder name" burn. The default is the folder name
    with its leading number taken off.
    """
    enabled: bool = True
    numbered: bool = False
    font_size: int = 0              # 0 = a size chosen from the tile
    font_family: str = ""
    align: str = "left"             # left | center | right, inside the tile
    vpos: str = "top"               # top | middle | bottom
    inset_x: int = 8
    inset_y: int = 6
    box: bool = True
    color: str = "#ffffff"


@dataclass
class LayoutSpec:
    """A saved look: band sizes plus the items drawn on them."""
    name: str = "Three Ribbon Studios"
    header_ratio: float = 0.22     # fraction of one tile's height
    footer_ratio: float = 0.0
    margin: int = 20                # inset from the frame edge, at 1920-wide
    font_family: str = "DejaVu Sans"
    items: List[OverlayItem] = field(default_factory=list)
    tile_label: TileLabelStyle = field(default_factory=TileLabelStyle)


def default_spec() -> LayoutSpec:
    """Studio name on the left, the date in the middle, bare timecode on the right.

    Nothing in here is a fixed burn. It is only the preset the window opens with,
    and every field can be edited or replaced.
    """
    return LayoutSpec(
        items=[
            OverlayItem(kind="text", text="Three Ribbon Studios", zone="header", align="left"),
            OverlayItem(kind="date", date_format="M-D-YY", date_source="folder", zone="header", align="center"),
            OverlayItem(kind="timecode", text="", zone="header", align="right"),
        ],
    )


def spec_to_dict(spec: LayoutSpec) -> dict:
    return asdict(spec)


def spec_from_dict(data: dict) -> LayoutSpec:
    items = [OverlayItem(**{k: v for k, v in item.items() if k in OverlayItem.__dataclass_fields__})
             for item in data.get("items") or []]
    known = {k: data[k] for k in ("name", "header_ratio", "footer_ratio", "margin", "font_family") if k in data}
    raw = data.get("tile_label") or {}
    tile = TileLabelStyle(**{k: raw[k] for k in TileLabelStyle.__dataclass_fields__ if k in raw})
    return LayoutSpec(items=items, tile_label=tile, **known)


_LEADING_NUMBER = re.compile(r"^\s*\d+[\s_\-.:]*\s*(.*)$")


def strip_angle_name(name: str) -> str:
    """Folder name without the leading angle number.

    ``05 GH2 Center`` becomes ``GH2 Center``. A separator of space, underscore,
    hyphen, dot, or colon is removed with the number (``05_``, ``05-``, ``05.``).
    A name that is only a number is kept, so the tile is not blank.
    """
    text = (name or "").strip()
    match = _LEADING_NUMBER.match(text)
    if not match:
        return text
    rest = (match.group(1) or "").strip()
    return rest or text


def tile_label_text(name: str, index: int, style: TileLabelStyle) -> str:
    """What a tile shows. ``index`` is 1-based and used only by the old numbered style."""
    if style.numbered:
        return f"{index}  {name}".strip()
    return strip_angle_name(name)


def save_preset(path: Path, spec: LayoutSpec) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(spec_to_dict(spec), indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def load_preset(path: Path) -> LayoutSpec:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"{path} is not a layout preset")
    return spec_from_dict(data)


def format_date(day: date, fmt: str) -> str:
    """Portable date text. M-D-YY is 10-23-26, with no leading zeros on the month or day."""
    yy = f"{day.year % 100:02d}"
    if fmt == "MM-DD-YY":
        return f"{day.month:02d}-{day.day:02d}-{yy}"
    if fmt == "M/D/YY":
        return f"{day.month}/{day.day}/{yy}"
    if fmt == "YYYY-MM-DD":
        return day.isoformat()
    if fmt == "D-M-YY":
        return f"{day.day}-{day.month}-{yy}"
    return f"{day.month}-{day.day}-{yy}"


def date_in_folder_name(name: str) -> Optional[date]:
    """Pull a shoot date out of a folder name, if one is written there."""
    m = _FOLDER_DATE.search(name or "")
    if not m:
        return None
    if m.group("y4"):
        year, month, day = int(m.group("y4")), int(m.group("m4")), int(m.group("d4"))
    else:
        month, day = int(m.group("m")), int(m.group("d"))
        year = int(m.group("y"))
        if year < 100:
            year += 2000
    try:
        return date(year, month, day)
    except ValueError:
        return None


def resolve_date(folder_name: str, source: str, fmt: str, today: Optional[date] = None) -> str:
    """The date string for a date item. Folder wins when it actually contains a date."""
    today = today or date.today()
    chosen = today
    if source != "today":
        found = date_in_folder_name(folder_name)
        if found is not None:
            chosen = found
    return format_date(chosen, fmt)


@dataclass
class Rect:
    x: int
    y: int
    w: int
    h: int


@dataclass
class PlacedLabel:
    """One burn, already resolved to this output size.

    x_expr and y_expr are the ffmpeg drawtext expressions. anchor_xy() evaluates
    the same expressions, which is what the preview draws.
    """
    kind: str
    text: str                  # words drawn, or the timecode prefix (empty means digits only)
    display: str               # what the preview paints, including a sample timecode
    zone: str
    align: str
    x_expr: str
    y_expr: str
    font_size: int
    color: str
    box: bool
    font_family: str


@dataclass
class FrameLayout:
    width: int
    height: int
    cols: int
    rows: int
    tile_w: int
    tile_h: int
    header_h: int
    footer_h: int
    margin: int
    tiles: List[Rect]          # absolute, so y already includes the header
    labels: List[PlacedLabel]
    tile_labels: List[PlacedLabel]
    font_family: str


def _even(n: int) -> int:
    n = max(0, int(round(n)))
    return n if n % 2 == 0 else n + 1


def _scale(n: int, width: int) -> int:
    """A pixel count authored at 1920-wide, scaled to this output width."""
    return int(round(n * width / FULL_GRID_WIDTH))


def anchor_xy(expr_x: str, expr_y: str, *, width: int, text_w: int, text_h: int) -> tuple:
    """Top-left pixel of a label. This is the preview's copy of the ffmpeg expression."""
    return _eval_expr(expr_x, width, text_w, text_h), _eval_expr(expr_y, width, text_w, text_h)


def _eval_expr(expr: str, width: int, text_w: int, text_h: int) -> int:
    """Evaluate the small expression language compute_layout emits. No names besides w and text size."""
    safe = expr.replace("text_w", str(int(text_w))).replace("text_h", str(int(text_h))).replace("w", str(int(width)))
    if not re.fullmatch(r"[0-9+\-*/(). ]+", safe):
        raise ValueError(f"unexpected layout expression {expr!r}")
    return int(eval(safe, {"__builtins__": {}}, {}))  # noqa: S307  the pattern above is the whole language


def compute_layout(n_angles: int, spec: LayoutSpec, *, preview: bool = False, folder_name: str = "",
                   sample_tc: str = "00:00:00:00", angle_names: Optional[Sequence[str]] = None,
                   today: Optional[date] = None) -> FrameLayout:
    """The output frame for `n_angles` at full size or at the half-resolution preview.

    Tiles are exactly 16:9. Width and height are even. Preview is half of full,
    so a 1920-wide frame becomes 960 wide and every band and tile scales with it.
    """
    n_angles = max(1, min(16, int(n_angles)))
    cols = 3 if n_angles <= 9 else 4
    rows = cols
    grid_w = PREVIEW_GRID_WIDTH if preview else FULL_GRID_WIDTH
    tile_w = grid_w // cols
    tile_h = tile_w * 9 // 16
    header_h = _even(spec.header_ratio * tile_h)
    footer_h = _even(spec.footer_ratio * tile_h)
    width = cols * tile_w
    height = header_h + rows * tile_h + footer_h
    if height % 2:
        header_h += 1
        height += 1
    margin = max(4, _scale(spec.margin, width))
    tiles = [Rect(c * tile_w, header_h + r * tile_h, tile_w, tile_h)
             for r in range(rows) for c in range(cols)]
    labels: List[PlacedLabel] = []
    for item in spec.items:
        family = item.font_family or spec.font_family
        size = max(8, _scale(item.font_size, width))
        ox = _scale(item.x, width)
        oy = _scale(item.y, width)
        if item.align == "right":
            x_expr = f"w-text_w-{margin}+{ox}" if ox else f"w-text_w-{margin}"
        elif item.align == "center":
            x_expr = f"(w-text_w)/2+{ox}" if ox else "(w-text_w)/2"
        else:
            x_expr = str(margin + ox)
        if item.zone == "footer" and footer_h:
            y_expr = f"{header_h + rows * tile_h}+({footer_h}-text_h)/2+{oy}" if oy else \
                f"{header_h + rows * tile_h}+({footer_h}-text_h)/2"
        elif item.zone == "grid":
            y_expr = str(header_h + max(0, oy))
        else:
            band = header_h or size
            y_expr = f"({band}-text_h)/2+{oy}" if oy else f"({band}-text_h)/2"
        if item.kind == "date":
            shown = resolve_date(folder_name, item.date_source, item.date_format, today)
        elif item.kind == "timecode":
            shown = f"{item.text}{sample_tc}"
        else:
            shown = item.text
        if item.kind == "timecode" or shown.strip():
            labels.append(PlacedLabel(
                kind=item.kind, text=item.text if item.kind == "timecode" else shown,
                display=shown, zone=item.zone, align=item.align, x_expr=x_expr, y_expr=y_expr,
                font_size=size, color=item.color or "#ffffff", box=bool(item.box),
                font_family=family,
            ))
    style = spec.tile_label or TileLabelStyle()
    tile_labels: List[PlacedLabel] = []
    names = list(angle_names or [])
    if style.enabled:
        family = style.font_family or spec.font_family
        inset_x = max(2, _scale(style.inset_x, width))
        inset_y = max(2, _scale(style.inset_y, width))
        for i, name in enumerate(names[:n_angles]):
            text = tile_label_text(name, i + 1, style)
            if not text:
                continue
            rect = tiles[i]
            size = max(11, rect.h // 11) if not style.font_size else max(8, _scale(style.font_size, width))
            if style.align == "right":
                x_expr = f"{rect.x}+{rect.w}-text_w-{inset_x}"
            elif style.align == "center":
                x_expr = f"{rect.x}+({rect.w}-text_w)/2"
            else:
                x_expr = f"{rect.x}+{inset_x}"
            if style.vpos == "bottom":
                y_expr = f"{rect.y}+{rect.h}-text_h-{inset_y}"
            elif style.vpos == "middle":
                y_expr = f"{rect.y}+({rect.h}-text_h)/2"
            else:
                y_expr = f"{rect.y}+{inset_y}"
            tile_labels.append(PlacedLabel(
                kind="tile", text=text, display=text, zone="grid", align=style.align,
                x_expr=x_expr, y_expr=y_expr, font_size=size, color=style.color or "#ffffff",
                box=bool(style.box), font_family=family,
            ))
    return FrameLayout(
        width=width, height=height, cols=cols, rows=rows, tile_w=tile_w, tile_h=tile_h,
        header_h=header_h, footer_h=footer_h, margin=margin, tiles=tiles, labels=labels,
        tile_labels=tile_labels, font_family=spec.font_family,
    )
