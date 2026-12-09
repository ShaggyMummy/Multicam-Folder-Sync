#!/usr/bin/env python3
"""Desktop window for multicam-folder-sync.

Run:  python3 gui.py

The sync itself stays in multicam_sync.py. This file only collects a folder,
a reference angle, and the same options the CLI has, then runs that engine on
a worker thread so the window keeps painting. Cancel sets a threading.Event
the engine checks between steps and inside the correlation loop.

Paths are pathlib.Path the whole way, so spaces and non-ASCII names stay intact.
"""
from __future__ import annotations

import json
import math
import os
import sys
import tempfile
import threading
from fractions import Fraction
from pathlib import Path

from PySide6.QtCore import Qt, QThread, QUrl, Signal
from PySide6.QtGui import QColor, QDesktopServices, QFont, QFontDatabase, QFontMetrics, QPainter, QPixmap
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QDialog, QDialogButtonBox, QDoubleSpinBox, QFileDialog,
    QFormLayout, QFrame, QGridLayout, QGroupBox, QHBoxLayout, QHeaderView, QLabel, QLineEdit, QListWidget,
    QMainWindow, QMessageBox, QProgressBar, QPushButton, QScrollArea, QSizePolicy, QSpinBox, QSplitter,
    QTabWidget, QTableWidget, QTableWidgetItem, QTextEdit, QVBoxLayout, QWidget, QColorDialog,
)

import multicam_sync as ms
import mvlayout
import resolve_send
import revise
from multiview import MultiviewOptions, render_layout_still

HERE = Path(__file__).resolve().parent


def install_bundled_font() -> None:
    """Make the shipped DejaVu Sans available to the preview, even on a Mac that does not have it installed."""
    bundled = HERE / "fonts" / "DejaVuSans.ttf"
    if bundled.is_file():
        QFontDatabase.addApplicationFont(str(bundled))


class LayoutPreview(QWidget):
    """A to-scale drawing of the output frame. Positions come from the same expressions ffmpeg uses."""

    def __init__(self):
        super().__init__()
        self.frame = None
        self.names: list = []
        self.setMinimumSize(280, 180)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self.setAutoFillBackground(True)

    def set_frame(self, frame, names) -> None:
        self.frame = frame
        self.names = list(names or [])
        self.update()

    def paintEvent(self, _event) -> None:
        painter = QPainter(self)
        painter.fillRect(self.rect(), QColor("#1a1a1a"))
        frame = self.frame
        if frame is None or frame.width <= 0 or frame.height <= 0:
            painter.end()
            return
        avail = self.rect().adjusted(6, 6, -6, -6)
        scale = min(avail.width() / frame.width, avail.height() / frame.height)
        ox = avail.x() + (avail.width() - frame.width * scale) / 2
        oy = avail.y() + (avail.height() - frame.height * scale) / 2
        painter.translate(ox, oy)
        painter.scale(scale, scale)
        painter.fillRect(0, 0, frame.width, frame.height, Qt.black)
        painter.setPen(QColor("#3a3a3a"))
        if frame.header_h:
            painter.drawLine(0, frame.header_h, frame.width, frame.header_h)
        if frame.footer_h:
            y = frame.height - frame.footer_h
            painter.drawLine(0, y, frame.width, y)
        for rect in frame.tiles:
            painter.fillRect(rect.x, rect.y, rect.w, rect.h, QColor("#2a2a2a"))
            painter.setPen(QColor("#666666"))
            painter.drawRect(rect.x, rect.y, rect.w - 1, rect.h - 1)
        for label in list(frame.labels) + list(getattr(frame, "tile_labels", None) or []):
            family = label.font_family or frame.font_family or "DejaVu Sans"
            font = QFont(family)
            font.setPixelSize(max(8, label.font_size))
            painter.setFont(font)
            fm = QFontMetrics(font)
            tw = fm.horizontalAdvance(label.display)
            th = fm.height()
            x, y = mvlayout.anchor_xy(label.x_expr, label.y_expr, width=frame.width, text_w=tw, text_h=th)
            if label.box:
                painter.fillRect(x - 4, y, tw + 8, th, QColor(0, 0, 0, 150))
            painter.setPen(QColor(label.color or "#ffffff"))
            painter.drawText(int(x), int(y) + fm.ascent(), label.display)
        painter.end()

HERE = Path(__file__).resolve().parent
FPS_CHOICES = ["From reference", "23.976", "24", "25", "29.97", "30", "50", "59.94", "60"]


def settings_file() -> Path:
    """Where the last folder and the option values are remembered. Same place on Mac and Linux."""
    return Path.home() / ".config" / "multicam-folder-sync" / "gui.json"


def load_settings(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def save_settings(path: Path, data: dict) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    except OSError:
        pass


class AngleGrid(QWidget):
    """Angle tiles that grow with the panel and keep a short, wide shape."""

    def __init__(self, on_click):
        super().__init__()
        self.on_click = on_click
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self.setMinimumHeight(120)
        self.tiles = []
        self.cols = 3
        self.slots = 9
        for i in range(16):
            btn = QPushButton(str(i + 1), self)
            btn.clicked.connect(lambda checked=False, n=i: self.on_click(n))
            self.tiles.append(btn)
        self._place()

    def set_shape(self, cols: int, slots: int) -> None:
        self.cols = max(1, cols)
        self.slots = max(1, slots)
        self._place()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._place()

    def _place(self) -> None:
        cols = self.cols
        rows = max(1, math.ceil(self.slots / cols))
        gap = 4
        avail_w = max(1, self.width())
        avail_h = max(1, self.height())
        tw = (avail_w - gap * (cols - 1)) / cols
        th = tw / 1.5
        if th * rows + gap * (rows - 1) > avail_h:
            th = (avail_h - gap * (rows - 1)) / rows
            tw = th * 1.5
        grid_w = tw * cols + gap * (cols - 1)
        grid_h = th * rows + gap * (rows - 1)
        x0 = max(0.0, (avail_w - grid_w) / 2)
        y0 = max(0.0, (avail_h - grid_h) / 2)
        for i, btn in enumerate(self.tiles):
            if i >= self.slots:
                btn.hide()
                continue
            r, c = divmod(i, cols)
            btn.setGeometry(
                int(x0 + c * (tw + gap)), int(y0 + r * (th + gap)), max(1, int(tw)), max(1, int(th)),
            )
            btn.show()


class SyncWorker(QThread):
    """Runs run_sync off the UI thread. Signals are the only way back to widgets."""

    progressed = Signal(str, float)
    succeeded = Signal(object)
    failed = Signal(str)
    cancelled = Signal()

    def __init__(self, root, opts, output, dry_run, experimental, debug, multiview, fill_bars=True, bars_mode="clip",
                 preview_timeline=False, plan=None, preview_layout=None, tc_start="00:00:00:00"):
        super().__init__()
        self.root = root
        self.opts = opts
        self.output = output
        self.dry_run = dry_run
        self.experimental = experimental
        self.debug = debug
        self.multiview = multiview
        self.fill_bars = fill_bars
        self.bars_mode = bars_mode
        self.preview_timeline = preview_timeline
        self.plan = plan
        self.preview_layout = preview_layout
        self.tc_start = tc_start
        self._cancel = threading.Event()

    def request_cancel(self) -> None:
        self._cancel.set()

    def run(self) -> None:
        try:
            def progress(message, fraction=None):
                self.progressed.emit(message, -1.0 if fraction is None else float(fraction))

            common = dict(
                output=self.output, dry_run=self.dry_run, experimental=self.experimental,
                debug_probes=self.debug, multiview=self.multiview, fill_bars=self.fill_bars,
                bars_mode=self.bars_mode, preview_timeline=self.preview_timeline,
                preview_layout=self.preview_layout, tc_start=self.tc_start,
                progress=progress, cancel=self._cancel,
            )
            if self.plan is not None:
                result = ms.publish_plan(self.plan, **common)
            else:
                result = ms.run_sync(self.root, self.opts, **common)
            self.succeeded.emit(result)
        except ms.Cancelled:
            self.cancelled.emit()
        except ms.ToolError as exc:
            self.failed.emit(str(exc))
        except Exception as exc:  # unexpected; show it instead of dying silently
            self.failed.emit(f"{type(exc).__name__}: {exc}")


class ResyncWorker(QThread):
    """A fresh audio sync, used to replace selected clips on a loaded timeline."""

    progressed = Signal(str, float)
    succeeded = Signal(object)
    failed = Signal(str)
    cancelled = Signal()

    def __init__(self, root, opts):
        super().__init__()
        self.root = root
        self.opts = opts
        self._cancel = threading.Event()

    def request_cancel(self) -> None:
        self._cancel.set()

    def run(self) -> None:
        try:
            def progress(message, fraction=None):
                self.progressed.emit(message, -1.0 if fraction is None else float(fraction))

            plan = ms.analyze(self.root, self.opts, progress=progress, cancel=self._cancel)
            ms._release_audio(plan)
            self.succeeded.emit(plan)
        except ms.Cancelled:
            self.cancelled.emit()
        except ms.ToolError as exc:
            self.failed.emit(str(exc))
        except Exception as exc:
            self.failed.emit(f"{type(exc).__name__}: {exc}")


class ResolveWorker(QThread):
    """Child-process Resolve import. The GUI thread only hears the result."""

    finished_msg = Signal(bool, str)

    def __init__(self, fcpxml: Path):
        super().__init__()
        self.fcpxml = fcpxml

    def run(self) -> None:
        ok, msg = resolve_send.import_timeline(self.fcpxml)
        self.finished_msg.emit(ok, msg)


class OverrideDialog(QDialog):
    """Write one manual position, or an exclusion, for the selected clip."""

    def __init__(self, parent, rel: str, position):
        super().__init__(parent)
        self.setWindowTitle("Override")
        self.rel = rel
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel(f"Clip: {rel}"))
        self.use_pos = QRadioButton("Place at this time on the reference timeline (seconds)")
        self.use_ex = QRadioButton("Leave this clip out of the timeline")
        self.use_pos.setChecked(True)
        self.pos = QDoubleSpinBox()
        self.pos.setRange(-100000.0, 100000.0)
        self.pos.setDecimals(3)
        self.pos.setValue(float(position) if position is not None else 0.0)
        layout.addWidget(self.use_pos)
        layout.addWidget(self.pos)
        layout.addWidget(self.use_ex)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def values(self):
        return None if self.use_ex.isChecked() else float(self.pos.value()), self.use_ex.isChecked()


class MainWindow(QMainWindow):
    def __init__(self, settings_path: Path | None = None):
        super().__init__()
        install_bundled_font()
        self.setWindowTitle("Multicam Folder Sync")
        # Comfortable on a 1080p display: the default is under 900 px tall, and the window still resizes.
        self.resize(1040, 820)
        self.setMinimumSize(860, 600)
        self.settings_path = settings_path or settings_file()
        self.saved = load_settings(self.settings_path)
        self.angles: list = []
        self.ref_number: int | None = None
        self.revision_plan = None
        self.revision_source = None
        self.output_touched = False
        self.worker: SyncWorker | None = None
        self.resolve_worker: ResolveWorker | None = None
        self.last_result = None
        self._rows: list = []
        self.layout_spec = mvlayout.default_spec()
        self._loading_item = False
        self.color_value = "#ffffff"
        self.setAcceptDrops(True)  # the gig folder can be dropped anywhere on the window
        self._build()
        self._apply_style()
        self._restore()
        self._refresh_resolve_button()

    # ------------------------------------------------------------------ layout
    def _build(self) -> None:
        central = QWidget()
        self.setCentralWidget(central)
        root = QVBoxLayout(central)
        root.setContentsMargins(8, 6, 8, 6)
        root.setSpacing(4)

        # Two short path rows. The output stays in sync with the folder until the user edits it.
        self.folder_edit = QLineEdit()
        self.folder_edit.setPlaceholderText("Drop a gig folder here, or browse")
        browse_folder = QPushButton("Browse…")
        browse_folder.clicked.connect(self._browse_folder)
        self.output_edit = QLineEdit()
        self.output_edit.setPlaceholderText("Default: <gig>/<gig name>.fcpxml")
        self.output_edit.textEdited.connect(self._output_edited)
        browse_out = QPushButton("Browse…")
        browse_out.clicked.connect(self._browse_output)
        paths = QGridLayout()
        paths.setHorizontalSpacing(6)
        paths.setVerticalSpacing(2)
        paths.addWidget(QLabel("Gig"), 0, 0)
        paths.addWidget(self.folder_edit, 0, 1)
        paths.addWidget(browse_folder, 0, 2)
        paths.addWidget(QLabel("Output"), 1, 0)
        paths.addWidget(self.output_edit, 1, 1)
        paths.addWidget(browse_out, 1, 2)
        root.addLayout(paths)

        tabs = QTabWidget()
        tabs.setDocumentMode(True)
        tabs.addTab(self._build_sync_page(), "Sync")
        tabs.addTab(self._build_layout_page(), "Multiview")
        self.tabs = tabs

        lower = QWidget()
        lower_layout = QVBoxLayout(lower)
        lower_layout.setContentsMargins(0, 0, 0, 0)
        lower_layout.setSpacing(4)
        # buttons, progress, log and the table are filled in below; the splitter keeps the top compact.
        self._lower = lower_layout
        split = QSplitter(Qt.Vertical)
        split.addWidget(tabs)
        split.addWidget(lower)
        split.setStretchFactor(0, 0)
        split.setStretchFactor(1, 1)
        top = self.settings_box.sizeHint().height() + 36
        split.setSizes([max(320, min(top, 500)), 300])
        root.addWidget(split, 1)
        self._lower_layout = lower_layout

        lower_layout.addLayout(self._build_buttons())
        self.progress = QProgressBar()
        self.progress.setRange(0, 1000)
        self.progress.setValue(0)
        self.progress.setFormat("%p%")
        self.progress.setFixedHeight(14)
        lower_layout.addWidget(self.progress)
        self.log = QTextEdit()
        self.log.setReadOnly(True)
        self.log.setFont(QFont("Menlo, Consolas, DejaVu Sans Mono", 11))
        self.log.setFixedHeight(48)
        lower_layout.addWidget(self.log)

        results_bar = QHBoxLayout()
        self.issues_only = QCheckBox("Show only LOW and flagged")
        self.issues_only.toggled.connect(self._refill_table)
        self.override_btn = QPushButton("Write override for selected…")
        self.override_btn.clicked.connect(self._write_override)
        self.override_btn.setEnabled(False)
        self.open_timeline_btn = QPushButton("Open timeline…")
        self.open_timeline_btn.setToolTip("Load a timeline this tool wrote and change it without syncing again.")
        self.open_timeline_btn.clicked.connect(self._open_timeline)
        self.resync_btn = QPushButton("Re-sync selected")
        self.resync_btn.setToolTip("Run audio sync again for the selected clip, or for flagged clips if none is selected.")
        self.resync_btn.clicked.connect(self._resync_selected)
        self.resync_btn.setEnabled(False)
        results_bar.addWidget(self.issues_only)
        results_bar.addWidget(self.open_timeline_btn)
        results_bar.addWidget(self.resync_btn)
        results_bar.addStretch(1)
        results_bar.addWidget(self.override_btn)
        lower_layout.addLayout(results_bar)

        self.table = QTableWidget(0, 8)
        self.table.setHorizontalHeaderLabels(
            ["Angle", "File", "Status", "Position", "PSR", "Slices", "Drift", "Notes"])
        self.table.setSelectionBehavior(QTableWidget.SelectRows)
        self.table.setSelectionMode(QTableWidget.SingleSelection)
        self.table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.table.verticalHeader().setVisible(False)
        self.table.horizontalHeader().setSectionResizeMode(1, QHeaderView.Stretch)
        self.table.horizontalHeader().setSectionResizeMode(7, QHeaderView.Stretch)
        self.table.itemSelectionChanged.connect(self._selection_changed)
        lower_layout.addWidget(self.table, 1)

    def _build_sync_page(self) -> QWidget:
        page = QWidget()
        row = QHBoxLayout(page)
        row.setContentsMargins(4, 4, 4, 4)
        row.setSpacing(8)
        self.angles_box = self._build_grid()
        self.settings_box = self._build_settings()
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        scroll.setWidget(self.settings_box)
        scroll.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Expanding)
        self.settings_scroll = scroll
        row.addWidget(self.angles_box, 3)
        row.addWidget(scroll, 2)
        return page

    def _build_grid(self) -> QWidget:
        box = QGroupBox("Angles")
        box.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        box.setToolTip("Click a tile to set the reference. Reading order matches Resolve’s multicam viewer. "
                       "Drop the gig folder anywhere on the window. Tiles grow with this panel.")
        layout = QVBoxLayout(box)
        layout.setContentsMargins(6, 6, 6, 4)
        layout.setSpacing(4)
        self.angle_grid = AngleGrid(self._pick_ref)
        self.tiles = self.angle_grid.tiles
        self.grid_host = self.angle_grid
        layout.addWidget(self.angle_grid, 1)
        self.grid_caption = QLabel("No gig folder yet.")
        layout.addWidget(self.grid_caption)
        return box

    def _build_settings(self) -> QWidget:
        box = QGroupBox("Settings")
        form = QFormLayout(box)
        form.setSpacing(2)
        form.setContentsMargins(8, 8, 8, 4)
        self.fps = QComboBox()
        self.fps.addItems(FPS_CHOICES)
        form.addRow("Timeline fps", self.fps)
        self.min_psr = self._spin(1.0, 80.0, 8.0, 1)
        self.low_psr = self._spin(1.0, 80.0, 12.0, 1)
        self.probe_spacing = self._spin(10.0, 3600.0, 300.0, 0)
        form.addRow("Minimum PSR", self.min_psr)
        form.addRow("Low-confidence PSR", self.low_psr)
        form.addRow("Probe spacing (s)", self.probe_spacing)
        self.order_check = QCheckBox("Keep each camera in file order")
        self.order_check.setChecked(True)
        self.reverse = QCheckBox("Reverse lane order (angle 1 on the top track)")
        self.experimental = QCheckBox("Also write a Multicam clip (direct)")
        self.experimental.setToolTip(
            "A second FCPXML with a real multicam clip. Verified in DaVinci Resolve 18.6 Studio "
            "on macOS Monterey. The stacked timeline is still the main file. "
            "The extra file is named *_multicam_experimental.fcpxml."
        )
        self.preview_timeline = QCheckBox("Also write Multicam-Preview timeline")
        self.preview_timeline.setToolTip(
            "A second timeline, in its own FCPXML, that lays the angles out like the Multiview tab. "
            "Editable in Resolve. The stacked timeline is still the main file."
        )
        self.debug = QCheckBox("Write the debug probe log")
        self.cache = QCheckBox("Cache extracted audio")
        self.cache.setChecked(True)
        for w in (self.order_check, self.reverse, self.experimental, self.preview_timeline, self.debug, self.cache):
            form.addRow(w)
        self.overrides = QLineEdit()
        self.overrides.setPlaceholderText("Optional JSON or CSV of manual positions")
        ov_btn = QPushButton("Browse…")
        ov_btn.clicked.connect(self._browse_overrides)
        ov_row = QHBoxLayout()
        ov_row.addWidget(self.overrides, 1)
        ov_row.addWidget(ov_btn)
        form.addRow("Overrides", ov_row)

        self.fill_bars = QCheckBox("Fill empty stretches with SMPTE bars")
        self.fill_bars.setChecked(True)
        self.fill_bars.setToolTip("Before, between, and after each angle's clips, up to the end of the timeline. "
                                  "The converted multicam then shows bars instead of an empty angle.")
        self.bars_mode = QComboBox()
        self.bars_mode.addItem("ProRes clip", "clip")
        self.bars_mode.addItem("FCP generator (experimental)", "generator")
        form.addRow(self.fill_bars)
        form.addRow("Bars", self.bars_mode)
        self.multiview = QCheckBox("Render multiview after sync")
        self.preview = QCheckBox("Preview size (half resolution)")
        self.mv_bars = QCheckBox("Empty tiles: SMPTE bars")
        self.mv_bars.setToolTip("Off: a black tile labeled NO INPUT. On: SMPTE bars in that gap. "
                                "This is only the multiview movie, not the Resolve timeline.")
        self.preview.toggled.connect(lambda _c: self._refresh_preview())
        form.addRow(self.multiview)
        form.addRow(self.preview)
        form.addRow(self.mv_bars)
        hint = QLabel("Header, date, and timecode are on the Multiview tab. Every label is editable.")
        hint.setWordWrap(True)
        form.addRow(hint)
        return box

    def _build_layout_page(self) -> QWidget:
        page = QWidget()
        row = QHBoxLayout(page)
        row.setContentsMargins(4, 4, 4, 4)
        row.setSpacing(8)
        left = QVBoxLayout()
        self.layout_preview = LayoutPreview()
        left.addWidget(self.layout_preview, 1)
        self.res_label = QLabel("")
        left.addWidget(self.res_label)
        still = QPushButton("Render still")
        still.setToolTip("One ffmpeg frame of black tiles, using the same layout as the video.")
        still.clicked.connect(self._render_still)
        left.addWidget(still)
        row.addLayout(left, 3)

        side = QVBoxLayout()
        bands = QHBoxLayout()
        self.header_pct = QSpinBox()
        self.header_pct.setRange(0, 80)
        self.header_pct.setSuffix("%")
        self.header_pct.setValue(22)
        self.footer_pct = QSpinBox()
        self.footer_pct.setRange(0, 80)
        self.footer_pct.setSuffix("%")
        self.header_pct.valueChanged.connect(lambda _v: self._refresh_preview())
        self.footer_pct.valueChanged.connect(lambda _v: self._refresh_preview())
        bands.addWidget(QLabel("Header"))
        bands.addWidget(self.header_pct)
        bands.addWidget(QLabel("Footer"))
        bands.addWidget(self.footer_pct)
        bands.addStretch(1)
        side.addLayout(bands)
        font_row = QHBoxLayout()
        self.font_combo = QComboBox()
        families = QFontDatabase.families()
        self.font_combo.addItems(families)
        if self.font_combo.findText("DejaVu Sans") < 0:
            self.font_combo.insertItem(0, "DejaVu Sans")
        self.font_combo.setCurrentText("DejaVu Sans")
        self.font_combo.currentTextChanged.connect(lambda _t: self._refresh_preview())
        font_row.addWidget(QLabel("Font"))
        font_row.addWidget(self.font_combo, 1)
        side.addLayout(font_row)
        tiles = QHBoxLayout()
        self.tile_labels = QCheckBox("Tile labels")
        self.tile_labels.setChecked(True)
        self.tile_labels.setToolTip("Folder name with the leading number removed. Shown on the preview and on the overlay.")
        self.tile_style = QComboBox()
        self.tile_style.addItem("Name", False)
        self.tile_style.addItem("Number and name", True)
        self.tile_size = QSpinBox()
        self.tile_size.setRange(0, 80)
        self.tile_size.setSpecialValueText("auto")
        self.tile_vpos = QComboBox()
        self.tile_vpos.addItems(["top", "middle", "bottom"])
        self.tile_align = QComboBox()
        self.tile_align.addItems(["left", "center", "right"])
        self.tile_box = QCheckBox("Box")
        self.tile_box.setChecked(True)
        for w in (self.tile_labels, self.tile_style, self.tile_size, self.tile_vpos, self.tile_align, self.tile_box):
            signal = w.currentTextChanged if isinstance(w, QComboBox) else (
                w.valueChanged if isinstance(w, QSpinBox) else w.toggled)
            signal.connect(lambda *_a: self._apply_tile_style())
        tiles.addWidget(self.tile_labels)
        tiles.addWidget(self.tile_style)
        tiles.addWidget(self.tile_size)
        tiles.addWidget(self.tile_vpos)
        tiles.addWidget(self.tile_align)
        tiles.addWidget(self.tile_box)
        side.addLayout(tiles)

        self.item_list = QListWidget()
        self.item_list.setMaximumHeight(88)
        self.item_list.currentRowChanged.connect(self._load_item_form)
        side.addWidget(self.item_list)
        item_btns = QHBoxLayout()
        add = QPushButton("Add")
        remove = QPushButton("Remove")
        reset = QPushButton("Reset")
        add.clicked.connect(self._add_item)
        remove.clicked.connect(self._remove_item)
        reset.clicked.connect(self._reset_layout)
        for b in (add, remove, reset):
            item_btns.addWidget(b)
        side.addLayout(item_btns)

        form = QFormLayout()
        form.setSpacing(3)
        self.item_kind = QComboBox()
        self.item_kind.addItems(["text", "date", "timecode"])
        self.item_text = QLineEdit()
        self.item_text.setPlaceholderText("Words, or a prefix in front of the timecode")
        self.item_date_fmt = QComboBox()
        self.item_date_fmt.addItems(mvlayout.DATE_FORMATS)
        self.item_date_src = QComboBox()
        self.item_date_src.addItems(["folder", "today"])
        self.item_zone = QComboBox()
        self.item_zone.addItems(mvlayout.ZONES)
        self.item_align = QComboBox()
        self.item_align.addItems(mvlayout.ALIGNS)
        self.item_x = QSpinBox()
        self.item_x.setRange(-800, 800)
        self.item_y = QSpinBox()
        self.item_y.setRange(-400, 400)
        self.item_size = QSpinBox()
        self.item_size.setRange(8, 160)
        self.item_size.setValue(36)
        self.color_btn = QPushButton("Color")
        self.color_btn.clicked.connect(self._pick_color)
        self.item_box = QCheckBox("Background box")
        for w in (self.item_kind, self.item_text, self.item_date_fmt, self.item_date_src,
                  self.item_zone, self.item_align, self.item_x, self.item_y, self.item_size, self.item_box):
            signal = w.currentTextChanged if isinstance(w, QComboBox) else (
                w.valueChanged if isinstance(w, QSpinBox) else w.textChanged if isinstance(w, QLineEdit) else w.toggled)
            signal.connect(lambda *_a: self._apply_item_form())
        form.addRow("Kind", self.item_kind)
        form.addRow("Text", self.item_text)
        form.addRow("Date format", self.item_date_fmt)
        form.addRow("Date from", self.item_date_src)
        form.addRow("Place", self.item_zone)
        form.addRow("Align", self.item_align)
        form.addRow("X offset", self.item_x)
        form.addRow("Y offset", self.item_y)
        form.addRow("Size", self.item_size)
        form.addRow(self.color_btn, self.item_box)
        side.addLayout(form)

        tc = QHBoxLayout()
        self.tc_start = QLineEdit("00:00:00:00")
        self.tc_start.setMaximumWidth(110)
        self.tc_start.textChanged.connect(lambda _t: self._refresh_preview())
        zero = QPushButton("00:00:00:00")
        hour = QPushButton("01:00:00:00")
        zero.clicked.connect(lambda: self.tc_start.setText("00:00:00:00"))
        hour.clicked.connect(lambda: self.tc_start.setText("01:00:00:00"))
        tc.addWidget(QLabel("Start TC"))
        tc.addWidget(self.tc_start)
        tc.addWidget(zero)
        tc.addWidget(hour)
        tc.addStretch(1)
        side.addLayout(tc)
        files = QHBoxLayout()
        load = QPushButton("Load preset…")
        save = QPushButton("Save preset…")
        load.clicked.connect(self._load_preset)
        save.clicked.connect(self._save_preset)
        files.addWidget(load)
        files.addWidget(save)
        files.addStretch(1)
        side.addLayout(files)
        side.addStretch(1)
        row.addLayout(side, 2)
        self._reload_item_list()
        return page

    def _build_buttons(self) -> QHBoxLayout:
        row = QHBoxLayout()
        self.dry_btn = QPushButton("Dry run")
        self.sync_btn = QPushButton("Sync && write")
        self.cancel_btn = QPushButton("Cancel")
        self.resolve_btn = QPushButton("Send to Resolve")
        self.open_folder_btn = QPushButton("Open output folder")
        self.open_report_btn = QPushButton("Open report")
        self.dry_btn.clicked.connect(lambda: self._start(dry=True))
        self.sync_btn.clicked.connect(lambda: self._start(dry=False))
        self.cancel_btn.clicked.connect(self._cancel)
        self.resolve_btn.clicked.connect(self._send_resolve)
        self.open_folder_btn.clicked.connect(self._open_folder)
        self.open_report_btn.clicked.connect(self._open_report)
        self.cancel_btn.setEnabled(False)
        self.open_folder_btn.setEnabled(False)
        self.open_report_btn.setEnabled(False)
        for b in (self.dry_btn, self.sync_btn, self.cancel_btn, self.resolve_btn, self.open_folder_btn, self.open_report_btn):
            row.addWidget(b)
        return row

    def _spin(self, lo, hi, value, decimals) -> QDoubleSpinBox:
        s = QDoubleSpinBox()
        s.setRange(lo, hi)
        s.setDecimals(decimals)
        s.setValue(value)
        return s

    def _apply_style(self) -> None:
        # A quiet dark window. Status colors are applied per table cell, not here.
        self.setStyleSheet("""
            QWidget { font-size: 12px; }
            QGroupBox { font-weight: 600; margin-top: 6px; }
            QPushButton { padding: 3px 8px; }
            QPushButton[ref="true"] { background: #8a5a00; color: white; font-weight: 600; }
            QTableWidget::item { padding: 1px 4px; }
        """)

    # ------------------------------------------------------------------ settings
    def _restore(self) -> None:
        s = self.saved
        if s.get("folder"):
            self.folder_edit.setText(s["folder"])
            self._load_folder(Path(s["folder"]), keep_ref=s.get("ref"))
        if s.get("output"):
            self.output_edit.setText(s["output"])
            self.output_touched = True
        self.fps.setCurrentText(s.get("fps", "From reference"))
        self.min_psr.setValue(float(s.get("min_psr", 8)))
        self.low_psr.setValue(float(s.get("low_psr", 12)))
        self.probe_spacing.setValue(float(s.get("probe_spacing", 300)))
        self.order_check.setChecked(bool(s.get("order_check", True)))
        self.reverse.setChecked(bool(s.get("reverse", False)))
        self.experimental.setChecked(bool(s.get("experimental", False)))
        self.preview_timeline.setChecked(bool(s.get("preview_timeline", False)))
        self.debug.setChecked(bool(s.get("debug", False)))
        self.cache.setChecked(bool(s.get("cache", True)))
        self.overrides.setText(s.get("overrides", ""))
        self.fill_bars.setChecked(bool(s.get("fill_bars", True)))
        mode = s.get("bars_mode", "clip")
        idx = self.bars_mode.findData(mode)
        self.bars_mode.setCurrentIndex(idx if idx >= 0 else 0)
        self.multiview.setChecked(bool(s.get("multiview", False)))
        self.preview.setChecked(bool(s.get("preview", False)))
        self.mv_bars.setChecked(bool(s.get("mv_bars", False)))
        if isinstance(s.get("layout"), dict):
            self.layout_spec = mvlayout.spec_from_dict(s["layout"])
        elif s.get("overlay_text"):
            # A 0.3 settings file stored one overlay string. Keep those words on the text item.
            self.layout_spec = mvlayout.default_spec()
            for item in self.layout_spec.items:
                if item.kind == "text":
                    item.text = s["overlay_text"]
                    break
        self.tc_start.setText(s.get("tc_start", "00:00:00:00"))
        self._apply_spec_to_form()

    def gather_settings(self) -> dict:
        return {
            "folder": self.folder_edit.text().strip(),
            "output": self.output_edit.text().strip(),
            "ref": self.ref_number,
            "fps": self.fps.currentText(),
            "min_psr": self.min_psr.value(),
            "low_psr": self.low_psr.value(),
            "probe_spacing": self.probe_spacing.value(),
            "order_check": self.order_check.isChecked(),
            "reverse": self.reverse.isChecked(),
            "experimental": self.experimental.isChecked(),
            "preview_timeline": self.preview_timeline.isChecked(),
            "debug": self.debug.isChecked(),
            "cache": self.cache.isChecked(),
            "overrides": self.overrides.text().strip(),
            "fill_bars": self.fill_bars.isChecked(),
            "bars_mode": self.bars_mode.currentData() or "clip",
            "multiview": self.multiview.isChecked(),
            "preview": self.preview.isChecked(),
            "mv_bars": self.mv_bars.isChecked(),
            "tc_start": self.tc_start.text().strip() or "00:00:00:00",
            "layout": mvlayout.spec_to_dict(self._current_spec()),
        }

    def closeEvent(self, event) -> None:
        save_settings(self.settings_path, self.gather_settings())
        if self.worker and self.worker.isRunning():
            self.worker.request_cancel()
        super().closeEvent(event)

    # ------------------------------------------------------------------ folder / grid
    def dragEnterEvent(self, event) -> None:
        if event.mimeData().hasUrls():
            event.acceptProposedAction()
        else:
            event.ignore()

    def dropEvent(self, event) -> None:
        for url in event.mimeData().urls():
            path = Path(url.toLocalFile())
            if path.is_file():
                path = path.parent
            if path.is_dir():
                self.folder_edit.setText(str(path))
                self.output_touched = False
                self._load_folder(path)
                event.acceptProposedAction()
                return
        event.ignore()

    def _browse_folder(self) -> None:
        start = self.folder_edit.text().strip() or str(Path.home())
        chosen = QFileDialog.getExistingDirectory(self, "Gig folder", start)
        if chosen:
            self.folder_edit.setText(chosen)
            self.output_touched = False
            self._load_folder(Path(chosen))

    def _browse_output(self) -> None:
        start = self.output_edit.text().strip() or self.folder_edit.text().strip() or str(Path.home())
        chosen, _ = QFileDialog.getSaveFileName(self, "Output FCPXML", start, "FCPXML (*.fcpxml)")
        if chosen:
            self.output_edit.setText(chosen)
            self.output_touched = True

    def _browse_overrides(self) -> None:
        start = self.overrides.text().strip() or self.folder_edit.text().strip() or str(Path.home())
        chosen, _ = QFileDialog.getSaveFileName(self, "Overrides file", start, "Overrides (*.json *.csv)")
        if chosen:
            self.overrides.setText(chosen)

    def _output_edited(self) -> None:
        self.output_touched = True

    def _current_spec(self) -> mvlayout.LayoutSpec:
        spec = self.layout_spec
        spec.header_ratio = self.header_pct.value() / 100.0
        spec.footer_ratio = self.footer_pct.value() / 100.0
        spec.font_family = self.font_combo.currentText() or "DejaVu Sans"
        if hasattr(self, "tile_labels"):
            style = spec.tile_label
            style.enabled = self.tile_labels.isChecked()
            style.numbered = bool(self.tile_style.currentData())
            style.font_size = int(self.tile_size.value())
            style.vpos = self.tile_vpos.currentText()
            style.align = self.tile_align.currentText()
            style.box = self.tile_box.isChecked()
        return spec

    def _apply_spec_to_form(self) -> None:
        spec = self.layout_spec
        self.header_pct.setValue(int(round(spec.header_ratio * 100)))
        self.footer_pct.setValue(int(round(spec.footer_ratio * 100)))
        if spec.font_family and self.font_combo.findText(spec.font_family) < 0:
            self.font_combo.insertItem(0, spec.font_family)
        if spec.font_family:
            self.font_combo.setCurrentText(spec.font_family)
        style = spec.tile_label
        self.tile_labels.setChecked(style.enabled)
        self.tile_style.setCurrentIndex(1 if style.numbered else 0)
        self.tile_size.setValue(int(style.font_size))
        self.tile_vpos.setCurrentText(style.vpos if style.vpos in ("top", "middle", "bottom") else "top")
        self.tile_align.setCurrentText(style.align if style.align in ("left", "center", "right") else "left")
        self.tile_box.setChecked(style.box)
        self._reload_item_list()

    def _apply_tile_style(self) -> None:
        if getattr(self, "_loading_item", False):
            return
        self._current_spec()
        self._refresh_preview()

    def _item_title(self, item: mvlayout.OverlayItem) -> str:
        if item.kind == "date":
            return f"Date {item.date_format} ({item.align})"
        if item.kind == "timecode":
            return f"Timecode {item.text or '(digits only)'} ({item.align})"
        return f"Text: {item.text or '(empty)'} ({item.align})"

    def _reload_item_list(self) -> None:
        row = self.item_list.currentRow()
        self.item_list.blockSignals(True)
        self.item_list.clear()
        for item in self.layout_spec.items:
            self.item_list.addItem(self._item_title(item))
        self.item_list.blockSignals(False)
        if self.layout_spec.items:
            self.item_list.setCurrentRow(max(0, min(row, len(self.layout_spec.items) - 1)))
        else:
            self._refresh_preview()

    def _load_item_form(self, row: int) -> None:
        if row < 0 or row >= len(self.layout_spec.items):
            return
        item = self.layout_spec.items[row]
        self._loading_item = True
        self.item_kind.setCurrentText(item.kind)
        self.item_text.setText(item.text)
        self.item_date_fmt.setCurrentText(item.date_format if item.date_format in mvlayout.DATE_FORMATS else "M-D-YY")
        self.item_date_src.setCurrentText(item.date_source if item.date_source in ("folder", "today") else "folder")
        self.item_zone.setCurrentText(item.zone if item.zone in mvlayout.ZONES else "header")
        self.item_align.setCurrentText(item.align if item.align in mvlayout.ALIGNS else "left")
        self.item_x.setValue(int(item.x))
        self.item_y.setValue(int(item.y))
        self.item_size.setValue(int(item.font_size))
        self.item_box.setChecked(bool(item.box))
        self.color_value = item.color or "#ffffff"
        self.color_btn.setStyleSheet(f"background: {self.color_value};")
        date = item.kind == "date"
        self.item_text.setEnabled(not date)
        self.item_date_fmt.setEnabled(date)
        self.item_date_src.setEnabled(date)
        self._loading_item = False
        self._refresh_preview()

    def _apply_item_form(self) -> None:
        if self._loading_item:
            return
        row = self.item_list.currentRow()
        if row < 0 or row >= len(self.layout_spec.items):
            return
        item = self.layout_spec.items[row]
        item.kind = self.item_kind.currentText()
        item.text = self.item_text.text()
        item.date_format = self.item_date_fmt.currentText()
        item.date_source = self.item_date_src.currentText()
        item.zone = self.item_zone.currentText()
        item.align = self.item_align.currentText()
        item.x = int(self.item_x.value())
        item.y = int(self.item_y.value())
        item.font_size = int(self.item_size.value())
        item.box = self.item_box.isChecked()
        item.color = self.color_value
        self.item_list.blockSignals(True)
        self.item_list.item(row).setText(self._item_title(item))
        self.item_list.blockSignals(False)
        date = item.kind == "date"
        self.item_text.setEnabled(not date)
        self.item_date_fmt.setEnabled(date)
        self.item_date_src.setEnabled(date)
        self._refresh_preview()

    def _refresh_preview(self) -> None:
        if not hasattr(self, "layout_preview"):
            return
        spec = self._current_spec()
        folder = Path(self.folder_edit.text().strip()).name if self.folder_edit.text().strip() else ""
        names = [a.name for a in self.angles]
        full = mvlayout.compute_layout(
            max(1, len(self.angles) or 9), spec, preview=False, folder_name=folder,
            sample_tc=self.tc_start.text().strip() or "00:00:00:00", angle_names=names,
        )
        prev = mvlayout.compute_layout(
            max(1, len(self.angles) or 9), spec, preview=True, folder_name=folder,
            sample_tc=self.tc_start.text().strip() or "00:00:00:00", angle_names=names,
        )
        shown = prev if self.preview.isChecked() else full
        self.layout_preview.set_frame(shown, names)
        self.res_label.setText(f"Full {full.width}×{full.height}    Preview {prev.width}×{prev.height}")

    def _add_item(self) -> None:
        self.layout_spec.items.append(mvlayout.OverlayItem(kind="text", text="Label", zone="header", align="left"))
        self._reload_item_list()
        self.item_list.setCurrentRow(len(self.layout_spec.items) - 1)

    def _remove_item(self) -> None:
        row = self.item_list.currentRow()
        if 0 <= row < len(self.layout_spec.items):
            del self.layout_spec.items[row]
            self._reload_item_list()

    def _reset_layout(self) -> None:
        self.layout_spec = mvlayout.default_spec()
        self._apply_spec_to_form()

    def _pick_color(self) -> None:
        chosen = QColorDialog.getColor(QColor(self.color_value), self, "Text color")
        if not chosen.isValid():
            return
        self.color_value = chosen.name()
        self.color_btn.setStyleSheet(f"background: {self.color_value};")
        self._apply_item_form()

    def _load_preset(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, "Load layout preset", str(HERE / "presets"), "JSON (*.json)")
        if not path:
            return
        try:
            self.layout_spec = mvlayout.load_preset(Path(path))
        except (OSError, ValueError, json.JSONDecodeError, TypeError) as exc:
            self._log(f"Could not load preset: {exc}")
            return
        self._apply_spec_to_form()
        self._log(f"Loaded layout {path}")

    def _save_preset(self) -> None:
        path, _ = QFileDialog.getSaveFileName(self, "Save layout preset", str(HERE / "presets" / "layout.json"), "JSON (*.json)")
        if not path:
            return
        mvlayout.save_preset(Path(path), self._current_spec())
        self._log(f"Saved layout {path}")

    def _render_still(self) -> None:
        spec = self._current_spec()
        folder = Path(self.folder_edit.text().strip()).name if self.folder_edit.text().strip() else ""
        names = [a.name for a in self.angles]
        out = Path(tempfile.mkdtemp(prefix="mcsync_still_")) / "layout.png"
        try:
            render_layout_still(
                spec, out, n_angles=max(1, len(self.angles) or 9), preview=self.preview.isChecked(),
                folder_name=folder, angle_names=names, tc_start=self.tc_start.text().strip() or "00:00:00:00",
            )
        except ms.ToolError as exc:
            self._log(str(exc))
            return
        dialog = QDialog(self)
        dialog.setWindowTitle(f"Layout still {out.parent.name}")
        layout = QVBoxLayout(dialog)
        label = QLabel()
        pix = QPixmap(str(out))
        label.setPixmap(pix.scaledToWidth(min(900, pix.width()), Qt.SmoothTransformation))
        layout.addWidget(label)
        layout.addWidget(QLabel(str(out)))
        dialog.resize(min(940, pix.width() + 40), min(760, pix.height() + 80))
        dialog.exec()

    def _fill_folder_name(self) -> None:
        """Kept so older call sites can drop the gig name onto the first text item."""
        folder = self.folder_edit.text().strip()
        if not folder:
            return
        for item in self.layout_spec.items:
            if item.kind == "text":
                item.text = Path(folder).name
                break
        self._reload_item_list()

    def set_folder(self, path: Path) -> None:
        """Used by tests and by the drop handler: point the window at a gig folder."""
        self.folder_edit.setText(str(path))
        self.output_touched = False
        self._load_folder(path)

    def _clear_revision(self) -> None:
        self.revision_plan = None
        self.revision_source = None
        if getattr(self, "sync_btn", None) is not None:
            self.sync_btn.setText("Sync && write")
        if getattr(self, "resync_btn", None) is not None:
            self.resync_btn.setEnabled(False)

    def _load_folder(self, path: Path, keep_ref=None) -> None:
        self._clear_revision()
        self.angles = []
        self.ref_number = None
        try:
            angles, warnings = ms.discover_angles(path)
        except ms.ToolError as exc:
            self._show_grid([])
            self.grid_caption.setText(str(exc))
            self._log(str(exc))
            return
        self.angles = angles
        self._show_grid(angles)
        for w in warnings:
            self._log(w)
        wanted = keep_ref if keep_ref is not None else self.saved.get("ref")
        numbers = [a.number for a in angles]
        if wanted in numbers:
            self._select_ref(int(wanted))
        elif numbers:
            self._select_ref(numbers[len(numbers) // 2])
        if not self.output_touched:
            self.output_edit.setText(str(path / f"{path.name}.fcpxml"))
        cols = 3 if len(angles) <= 9 else 4
        self.grid_caption.setText(
            f"{len(angles)} angle(s), {cols}×{cols}. "
            + (f"Reference: folder {self.ref_number}." if self.ref_number else "Pick a reference.")
        )
        self._refresh_preview()

    def _show_grid(self, angles) -> None:
        cols = 4 if len(angles) > 9 else 3
        slots = cols * cols
        self.angle_grid.set_shape(cols, slots)
        for i, btn in enumerate(self.tiles):
            if i >= slots:
                continue
            if i < len(angles):
                a = angles[i]
                btn.setEnabled(True)
                btn.setText(f"{i + 1}\n{a.name}\n{len(a.clips)} clip{'s' if len(a.clips) != 1 else ''}")
                btn.setProperty("folder", a.number)
            else:
                btn.setEnabled(False)
                btn.setText("")
                btn.setProperty("folder", None)
            btn.setProperty("ref", False)
            btn.style().unpolish(btn)
            btn.style().polish(btn)

    def _pick_ref(self, index: int) -> None:
        if index >= len(self.angles):
            return
        self._select_ref(self.angles[index].number)

    def _select_ref(self, number: int) -> None:
        self.ref_number = number
        for i, btn in enumerate(self.tiles):
            on = i < len(self.angles) and self.angles[i].number == number
            btn.setProperty("ref", on)
            btn.style().unpolish(btn)
            btn.style().polish(btn)
        if self.angles:
            cols = 3 if len(self.angles) <= 9 else 4
            self.grid_caption.setText(f"{len(self.angles)} angle(s), {cols}×{cols} grid. Reference: folder {number}.")

    def tile_text(self, index: int) -> str:
        return self.tiles[index].text() if 0 <= index < len(self.tiles) else ""

    # ------------------------------------------------------------------ run
    def _log(self, message: str) -> None:
        self.log.append(message.rstrip())

    def _options(self) -> ms.Options:
        folder = Path(self.folder_edit.text().strip())
        fps_text = self.fps.currentText()
        fps = None if fps_text == "From reference" else ms.parse_fps_arg(fps_text)
        overrides = self.overrides.text().strip()
        return ms.Options(
            ref=int(self.ref_number),
            fps=fps,
            min_psr=float(self.min_psr.value()),
            low_conf_psr=float(self.low_psr.value()),
            probe_spacing_s=float(self.probe_spacing.value()),
            order_check=self.order_check.isChecked(),
            reverse_lanes=self.reverse.isChecked(),
            debug=self.debug.isChecked(),
            overrides=Path(overrides) if overrides else None,
            cache_dir=None if not self.cache.isChecked() else Path.home() / ".cache" / "multicam-folder-sync",
            jobs=min(4, os.cpu_count() or 2),
        )

    def _multiview_options(self, dry: bool) -> MultiviewOptions | None:
        if dry or not self.multiview.isChecked():
            return None
        return MultiviewOptions(
            preview=self.preview.isChecked(),
            tc_start=self.tc_start.text().strip() or "00:00:00:00",
            layout=self._current_spec(),
            gaps="bars" if self.mv_bars.isChecked() else "black",
        )

    def _start(self, dry: bool) -> None:
        if self.revision_plan is not None:
            self._start_revision(dry)
            return
        folder_text = self.folder_edit.text().strip()
        if not folder_text:
            self._log("Choose a gig folder first.")
            return
        if self.ref_number is None:
            self._log("Click an angle tile to set the reference.")
            return
        output = Path(self.output_edit.text().strip()) if self.output_edit.text().strip() else None
        if not dry and output is None:
            folder = Path(folder_text)
            output = folder / f"{folder.name}.fcpxml"
            self.output_edit.setText(str(output))
        try:
            if self.multiview.isChecked() and not dry:
                ms.parse_timecode(self.tc_start.text().strip() or "00:00:00:00", Fraction(24))
            opts = self._options()
        except ms.ToolError as exc:
            self._log(str(exc))
            return
        save_settings(self.settings_path, self.gather_settings())
        self._set_busy(True)
        self.progress.setValue(0)
        self._log("Dry run…" if dry else "Syncing…")
        self.worker = SyncWorker(
            Path(folder_text), opts, output, dry, self.experimental.isChecked(),
            self.debug.isChecked(), self._multiview_options(dry),
            fill_bars=self.fill_bars.isChecked(), bars_mode=self.bars_mode.currentData() or "clip",
            preview_timeline=self.preview_timeline.isChecked(),
            preview_layout=self._current_spec() if self.preview_timeline.isChecked() else None,
            tc_start=self.tc_start.text().strip() or "00:00:00:00",
        )
        self.worker.progressed.connect(self._on_progress)
        self.worker.succeeded.connect(self._on_success)
        self.worker.failed.connect(self._on_fail)
        self.worker.cancelled.connect(self._on_cancel)
        self.worker.start()

    def _start_revision(self, dry: bool) -> None:
        output = Path(self.output_edit.text().strip()) if self.output_edit.text().strip() else None
        if output is None and self.revision_source is not None:
            output = revise.next_revision_path(self.revision_source)
            self.output_edit.setText(str(output))
        if output is None:
            self._log("Set an output path for the revision.")
            return
        try:
            if self.multiview.isChecked() and not dry:
                ms.parse_timecode(self.tc_start.text().strip() or "00:00:00:00", Fraction(24))
            plan = revise.plan_from_dict(revise.plan_to_dict(self.revision_plan))
            plan.opts.reverse_lanes = self.reverse.isChecked()
            if self.ref_number is not None:
                plan.opts.ref = int(self.ref_number)
            overrides = self.overrides.text().strip()
            if overrides:
                revise.apply_overrides(plan, ms.load_overrides(Path(overrides)))
        except ms.ToolError as exc:
            self._log(str(exc))
            return
        save_settings(self.settings_path, self.gather_settings())
        self._set_busy(True)
        self.progress.setValue(0)
        self._log("Dry run of the revision…" if dry else f"Writing revision {output.name}…")
        self.worker = SyncWorker(
            plan.root, plan.opts, output, dry, self.experimental.isChecked(),
            self.debug.isChecked(), self._multiview_options(dry),
            fill_bars=self.fill_bars.isChecked(), bars_mode=self.bars_mode.currentData() or "clip",
            preview_timeline=self.preview_timeline.isChecked(), plan=plan,
            preview_layout=self._current_spec(),
            tc_start=self.tc_start.text().strip() or "00:00:00:00",
        )
        self.worker.progressed.connect(self._on_progress)
        self.worker.succeeded.connect(self._on_success)
        self.worker.failed.connect(self._on_fail)
        self.worker.cancelled.connect(self._on_cancel)
        self.worker.start()

    def _open_timeline(self) -> None:
        path, _filt = QFileDialog.getOpenFileName(self, "Open existing timeline", str(Path.home()), "FCPXML (*.fcpxml)")
        if not path:
            return
        try:
            plan, notes = revise.load_timeline(Path(path))
        except ms.ToolError as exc:
            self._log(str(exc))
            return
        missing = revise.missing_media(plan)
        if missing:
            answer = QMessageBox.question(
                self, "Relink media",
                f"{len(missing)} clip(s) are not at the path saved in this timeline.\n\n"
                "Choose the gig folder they moved to? Folders are matched by name, files by name.",
            )
            if answer == QMessageBox.Yes:
                folder = QFileDialog.getExistingDirectory(self, "Gig folder")
                if folder:
                    revise.relink(plan, Path(folder))
                    notes.append(f"Relinked under {folder}.")
        self.revision_plan = plan
        self.revision_source = Path(path)
        self.folder_edit.blockSignals(True)
        self.folder_edit.setText(str(plan.root))
        self.folder_edit.blockSignals(False)
        self.angles = plan.angles
        self._show_grid(plan.angles)
        ref = plan.opts.ref if any(a.number == plan.opts.ref for a in plan.angles) else plan.angles[0].number
        self._select_ref(ref)
        self.reverse.setChecked(bool(plan.opts.reverse_lanes))
        self.fill_bars.setChecked(bool(getattr(plan, "fill_bars", False)))
        mode = getattr(plan, "bars_mode", None) or "clip"
        idx = self.bars_mode.findData(mode)
        if idx >= 0:
            self.bars_mode.setCurrentIndex(idx)
        self.experimental.setChecked(bool(getattr(plan, "multicam_clip", False)))
        self.preview_timeline.setChecked(bool(getattr(plan, "preview_timeline", False)))
        self.output_touched = True
        self.output_edit.setText(str(revise.next_revision_path(Path(path))))
        self.sync_btn.setText("Write revision")
        self.resync_btn.setEnabled(True)
        self.show_rows(ms.clip_results(plan))
        for note in notes:
            self._log(note)
        for warning in plan.warnings[:8]:
            self._log(warning)
        self._log(f"Loaded {Path(path).name}. Sync will not run again until you re-sync.")
        self._refresh_preview()

    def _resync_rels(self) -> set:
        row = self._selected_row()
        if row is not None:
            return {row.rel}
        rels = set()
        for clip in self.revision_plan.clips:
            label = ms.clip_status_label(clip)
            if label in ("LOW", "FLAG", "SKIP", "loaded"):
                rels.add(clip.rel)
        return rels

    def _resync_selected(self) -> None:
        if self.revision_plan is None:
            self._log("Open a timeline before re-syncing.")
            return
        rels = self._resync_rels()
        if not rels:
            self._log("Select a clip, or open a timeline that has flagged clips.")
            return
        whole = getattr(self.revision_plan, "recovered", "") == "fcpxml" or any(
            c.method == "loaded" for c in self.revision_plan.clips
        )
        self._set_busy(True)
        self._log("Re-syncing the whole timeline (this file has no sync sidecar)…" if whole
                  else f"Re-syncing {len(rels)} clip(s)…")
        self._resync_whole = whole
        self._resync_rels = rels
        self.worker = ResyncWorker(self.revision_plan.root, self._options())
        self.worker.progressed.connect(self._on_progress)
        self.worker.succeeded.connect(self._on_resync)
        self.worker.failed.connect(self._on_fail)
        self.worker.cancelled.connect(self._on_cancel)
        self.worker.start()

    def _on_resync(self, fresh) -> None:
        self._set_busy(False)
        if getattr(self, "_resync_whole", False):
            self.revision_plan = fresh
            self._log("Replaced the loaded plan with a new audio sync. Click Write revision to save it.")
        else:
            count = revise.merge_resync(self.revision_plan, fresh, self._resync_rels)
            self._log(f"Updated {count} clip(s). The others stayed put. Click Write revision to save.")
        self.angles = self.revision_plan.angles
        self._show_grid(self.angles)
        if self.ref_number is not None:
            self._select_ref(self.ref_number)
        self.show_rows(ms.clip_results(self.revision_plan))
        self.resync_btn.setEnabled(True)

    def _set_busy(self, busy: bool) -> None:
        self.dry_btn.setEnabled(not busy)
        self.sync_btn.setEnabled(not busy)
        self.open_timeline_btn.setEnabled(not busy)
        self.resync_btn.setEnabled((not busy) and self.revision_plan is not None)
        self.cancel_btn.setEnabled(busy)
        self.resolve_btn.setEnabled((not busy) and resolve_send.resolve_module_dir() is not None)

    def _cancel(self) -> None:
        if self.worker and self.worker.isRunning():
            self.worker.request_cancel()
            self._log("Cancelling…")

    def _on_progress(self, message: str, fraction: float) -> None:
        if message:
            self._log(message)
        if fraction >= 0:
            self.progress.setValue(int(max(0.0, min(1.0, fraction)) * 1000))

    def _on_success(self, result) -> None:
        self._set_busy(False)
        self.progress.setValue(1000)
        self.last_result = result
        self.show_rows(result.rows)
        self._log(result.summary)
        wrote = result.fcpxml is not None
        self.open_folder_btn.setEnabled(wrote or result.probes_txt is not None)
        self.open_report_btn.setEnabled(result.report_txt is not None)
        if self.revision_plan is not None and result.fcpxml is not None:
            self.revision_plan = result.plan
            self.revision_source = result.fcpxml
            nxt = revise.next_revision_path(result.fcpxml)
            self.output_edit.setText(str(nxt))
            self.output_touched = True
            self._log(f"Next revision will be {nxt.name}.")
        if result.dry_run:
            self._log("Dry run finished. Nothing was written." if not result.probes_txt
                      else f"Dry run finished. Probe log: {result.probes_txt}")

    def _on_fail(self, message: str) -> None:
        self._set_busy(False)
        self._log(f"ERROR: {message}")

    def _on_cancel(self) -> None:
        self._set_busy(False)
        self._log("Cancelled.")

    # ------------------------------------------------------------------ results
    def show_rows(self, rows) -> None:
        self._rows = list(rows)
        self._refill_table()

    def _refill_table(self) -> None:
        rows = self._rows
        if self.issues_only.isChecked():
            rows = [r for r in rows if r.status in ("LOW", "FLAG", "SKIP")]
        self.table.setRowCount(len(rows))
        colors = {"OK": "#1f7a3a", "LOW": "#8a6a00", "FLAG": "#9d2c2c", "SKIP": "#9d2c2c", "loaded": "#2c6e9b"}
        for r, row in enumerate(rows):
            slices_ = f"{row.probes_ok}/{row.probes_total}" if row.probes_total else ""
            drift = "" if row.drift_ms is None else f"{row.drift_ms:.0f} ms"
            psr = "" if row.psr is None else f"{row.psr:.1f}"
            values = [
                str(row.angle), row.file, row.status, row.timecode or "—",
                psr or "—", slices_ or "—", drift or "—", row.notes,
            ]
            for c, text in enumerate(values):
                item = QTableWidgetItem(text)
                if c == 2:
                    item.setForeground(QColor(colors.get(row.status, "#ddd")))
                    font = item.font()
                    font.setBold(True)
                    item.setFont(font)
                item.setData(Qt.UserRole, row if c == 0 else None)
                self.table.setItem(r, c, item)
        self._selection_changed()

    def _selected_row(self):
        items = self.table.selectedItems()
        if not items:
            return None
        item = self.table.item(items[0].row(), 0)
        return item.data(Qt.UserRole) if item else None

    def _selection_changed(self) -> None:
        self.override_btn.setEnabled(self._selected_row() is not None and self.worker is None or (
            self._selected_row() is not None and self.worker is not None and not self.worker.isRunning()))

    def _write_override(self) -> None:
        row = self._selected_row()
        if row is None:
            return
        dialog = OverrideDialog(self, row.rel, row.position_s)
        if dialog.exec() != QDialog.Accepted:
            return
        position, exclude = dialog.values()
        path_text = self.overrides.text().strip()
        if not path_text:
            folder = self.folder_edit.text().strip()
            if not folder:
                self._log("Set an overrides file, or a gig folder, first.")
                return
            path = Path(folder) / "overrides.json"
            self.overrides.setText(str(path))
        else:
            path = Path(path_text)
        try:
            ms.upsert_override(path, row.rel, position=position, exclude=exclude)
        except (ms.ToolError, OSError, json.JSONDecodeError) as exc:
            self._log(f"Could not write the override: {exc}")
            return
        what = "excluded" if exclude else f"position {position:.3f}s"
        self._log(f"Wrote {what} for {row.rel} in {path}. Run sync again to apply it.")

    def _open_folder(self) -> None:
        target = None
        if self.last_result and self.last_result.fcpxml:
            target = self.last_result.fcpxml.parent
        elif self.last_result and self.last_result.probes_txt:
            target = self.last_result.probes_txt.parent
        elif self.output_edit.text().strip():
            target = Path(self.output_edit.text().strip()).parent
        if target:
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(target)))

    def _open_report(self) -> None:
        if self.last_result and self.last_result.report_txt:
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(self.last_result.report_txt)))

    # ------------------------------------------------------------------ Resolve
    def _refresh_resolve_button(self) -> None:
        module = resolve_send.resolve_module_dir()
        if module is None:
            self.resolve_btn.setEnabled(False)
            self.resolve_btn.setToolTip(
                "DaVinci Resolve Studio’s scripting module was not found. "
                "Install Resolve Studio, or set RESOLVE_SCRIPT_API to its Developer/Scripting directory. "
                "This check only looks for the file; it does not connect to Resolve."
            )
        else:
            self.resolve_btn.setEnabled(True)
            self.resolve_btn.setToolTip(f"Import the written FCPXML into the open Resolve project.\nModule: {module}")

    def _send_resolve(self) -> None:
        if not self.last_result or not self.last_result.fcpxml:
            self._log("Sync and write a timeline first, then send that file.")
            return
        # The import runs in a child process with a timeout. This thread only waits for that process.
        self.resolve_btn.setEnabled(False)
        self._log("Asking Resolve to import the timeline…")
        self.resolve_worker = ResolveWorker(self.last_result.fcpxml)
        self.resolve_worker.finished_msg.connect(self._resolve_done)
        self.resolve_worker.start()

    def _resolve_done(self, ok: bool, message: str) -> None:
        self._refresh_resolve_button()
        self._log(message if ok else f"Resolve: {message}")
        if not ok:
            QMessageBox.warning(self, "Resolve", message)


def main() -> int:
    app = QApplication(sys.argv)
    app.setApplicationName("Multicam Folder Sync")
    win = MainWindow()
    win.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
