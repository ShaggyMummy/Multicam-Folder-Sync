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
import os
import sys
import threading
from fractions import Fraction
from pathlib import Path

from PySide6.QtCore import Qt, QThread, QUrl, Signal
from PySide6.QtGui import QColor, QDesktopServices, QFont
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QDoubleSpinBox, QFileDialog, QFormLayout,
    QGridLayout, QGroupBox, QHBoxLayout, QHeaderView, QLabel, QLineEdit, QMainWindow,
    QMessageBox, QPushButton, QSpinBox, QSplitter, QTableWidget, QTableWidgetItem,
    QTextEdit, QVBoxLayout, QWidget, QDialog, QDialogButtonBox, QRadioButton,
    QProgressBar, QSizePolicy,
)

import multicam_sync as ms
import resolve_send
from multiview import MultiviewOptions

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


class SyncWorker(QThread):
    """Runs run_sync off the UI thread. Signals are the only way back to widgets."""

    progressed = Signal(str, float)
    succeeded = Signal(object)
    failed = Signal(str)
    cancelled = Signal()

    def __init__(self, root, opts, output, dry_run, experimental, debug, multiview):
        super().__init__()
        self.root = root
        self.opts = opts
        self.output = output
        self.dry_run = dry_run
        self.experimental = experimental
        self.debug = debug
        self.multiview = multiview
        self._cancel = threading.Event()

    def request_cancel(self) -> None:
        self._cancel.set()

    def run(self) -> None:
        try:
            def progress(message, fraction=None):
                self.progressed.emit(message, -1.0 if fraction is None else float(fraction))

            result = ms.run_sync(
                self.root, self.opts, output=self.output, dry_run=self.dry_run,
                experimental=self.experimental, debug_probes=self.debug, multiview=self.multiview,
                progress=progress, cancel=self._cancel,
            )
            self.succeeded.emit(result)
        except ms.Cancelled:
            self.cancelled.emit()
        except ms.ToolError as exc:
            self.failed.emit(str(exc))
        except Exception as exc:  # unexpected; show it instead of dying silently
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
        self.setWindowTitle("Multicam Folder Sync")
        self.resize(1180, 820)
        self.settings_path = settings_path or settings_file()
        self.saved = load_settings(self.settings_path)
        self.angles: list = []
        self.ref_number: int | None = None
        self.output_touched = False
        self.worker: SyncWorker | None = None
        self.resolve_worker: ResolveWorker | None = None
        self.last_result = None
        self._rows: list = []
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

        # Folder and output. The output stays in sync with the folder until the user edits it.
        paths = QFormLayout()
        self.folder_edit = QLineEdit()
        self.folder_edit.setPlaceholderText("Gig folder — the parent of the numbered angle folders")
        browse_folder = QPushButton("Browse…")
        browse_folder.clicked.connect(self._browse_folder)
        folder_row = QHBoxLayout()
        folder_row.addWidget(self.folder_edit, 1)
        folder_row.addWidget(browse_folder)
        paths.addRow("Gig folder", folder_row)
        self.output_edit = QLineEdit()
        self.output_edit.setPlaceholderText("Default: <gig folder>/<gig name>.fcpxml")
        self.output_edit.textEdited.connect(self._output_edited)
        browse_out = QPushButton("Browse…")
        browse_out.clicked.connect(self._browse_output)
        out_row = QHBoxLayout()
        out_row.addWidget(self.output_edit, 1)
        out_row.addWidget(browse_out)
        paths.addRow("Output", out_row)
        root.addLayout(paths)
        hint = QLabel("Drop a gig folder anywhere on this window. Click a tile to choose the reference angle. "
                      "The grid is reading order, the same order Resolve’s multicam viewer uses.")
        hint.setWordWrap(True)
        root.addWidget(hint)

        splitter = QSplitter(Qt.Horizontal)
        splitter.addWidget(self._build_grid())
        splitter.addWidget(self._build_settings())
        splitter.setStretchFactor(0, 3)
        splitter.setStretchFactor(1, 2)
        root.addWidget(splitter, 2)

        root.addLayout(self._build_buttons())
        self.progress = QProgressBar()
        self.progress.setRange(0, 1000)
        self.progress.setValue(0)
        self.progress.setFormat("%p%")
        root.addWidget(self.progress)
        self.log = QTextEdit()
        self.log.setReadOnly(True)
        self.log.setFont(QFont("Menlo, Consolas, DejaVu Sans Mono", 11))
        self.log.setMinimumHeight(90)
        self.log.setMaximumHeight(160)
        root.addWidget(self.log)

        results_bar = QHBoxLayout()
        self.issues_only = QCheckBox("Show only LOW and flagged")
        self.issues_only.toggled.connect(self._refill_table)
        self.override_btn = QPushButton("Write override for selected…")
        self.override_btn.clicked.connect(self._write_override)
        self.override_btn.setEnabled(False)
        results_bar.addWidget(self.issues_only)
        results_bar.addStretch(1)
        results_bar.addWidget(self.override_btn)
        root.addLayout(results_bar)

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
        root.addWidget(self.table, 3)

    def _build_grid(self) -> QWidget:
        box = QGroupBox("Angle map")
        layout = QVBoxLayout(box)
        self.grid_host = QWidget()
        self.grid = QGridLayout(self.grid_host)
        self.grid.setSpacing(6)
        self.tiles: list[QPushButton] = []
        # 16 buttons cover a 4x4 viewer. A 3x3 gig hides the last seven.
        for i in range(16):
            btn = QPushButton(f"{i + 1}")
            btn.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
            btn.setMinimumSize(120, 72)
            btn.clicked.connect(lambda checked=False, n=i: self._pick_ref(n))
            self.tiles.append(btn)
            self.grid.addWidget(btn, i // 4, i % 4)
        layout.addWidget(self.grid_host, 1)
        self.grid_caption = QLabel("No gig folder yet.")
        self.grid_caption.setWordWrap(True)
        layout.addWidget(self.grid_caption)
        return box

    def _build_settings(self) -> QWidget:
        box = QGroupBox("Settings")
        form = QFormLayout(box)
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
        self.experimental = QCheckBox("Also write the experimental multicam FCPXML")
        self.debug = QCheckBox("Write the debug probe log")
        self.cache = QCheckBox("Cache extracted audio")
        self.cache.setChecked(True)
        for w in (self.order_check, self.reverse, self.experimental, self.debug, self.cache):
            form.addRow(w)
        self.overrides = QLineEdit()
        self.overrides.setPlaceholderText("Optional JSON or CSV of manual positions")
        ov_btn = QPushButton("Browse…")
        ov_btn.clicked.connect(self._browse_overrides)
        ov_row = QHBoxLayout()
        ov_row.addWidget(self.overrides, 1)
        ov_row.addWidget(ov_btn)
        form.addRow("Overrides", ov_row)

        self.multiview = QCheckBox("Render ATEM-style multiview")
        self.preview = QCheckBox("Preview size (960×540, low bitrate)")
        form.addRow(self.multiview)
        form.addRow(self.preview)
        self.overlay_on = QCheckBox("Text overlay")
        self.overlay_text = QLineEdit()
        self.overlay_text.setPlaceholderText("Burned title, or leave empty")
        use_name = QPushButton("Use folder name")
        use_name.clicked.connect(self._fill_folder_name)
        text_row = QHBoxLayout()
        text_row.addWidget(self.overlay_text, 1)
        text_row.addWidget(use_name)
        self.overlay_v = QComboBox()
        self.overlay_v.addItems(["top", "bottom"])
        self.overlay_h = QComboBox()
        self.overlay_h.addItems(["left", "center", "right"])
        self.overlay_h.setCurrentText("center")
        self.overlay_size = QSpinBox()
        self.overlay_size.setRange(12, 160)
        self.overlay_size.setValue(42)
        form.addRow(self.overlay_on)
        form.addRow("Overlay text", text_row)
        pos = QHBoxLayout()
        pos.addWidget(self.overlay_v)
        pos.addWidget(self.overlay_h)
        pos.addWidget(QLabel("px"))
        pos.addWidget(self.overlay_size)
        form.addRow("Overlay position", pos)

        self.tc_on = QCheckBox("Burn timeline timecode")
        self.tc_start = QLineEdit("00:00:00:00")
        self.tc_start.setMinimumWidth(128)
        hour = QPushButton("01:00:00:00")
        hour.clicked.connect(lambda: self.tc_start.setText("01:00:00:00"))
        zero = QPushButton("00:00:00:00")
        zero.clicked.connect(lambda: self.tc_start.setText("00:00:00:00"))
        tc_row = QHBoxLayout()
        tc_row.addWidget(self.tc_start)
        tc_row.addWidget(zero)
        tc_row.addWidget(hour)
        tc_row.addStretch(1)
        self.tc_v = QComboBox()
        self.tc_v.addItems(["top", "bottom"])
        self.tc_v.setCurrentText("bottom")
        self.tc_h = QComboBox()
        self.tc_h.addItems(["left", "center", "right"])
        self.tc_h.setCurrentText("center")
        tc_pos = QHBoxLayout()
        tc_pos.addWidget(self.tc_v)
        tc_pos.addWidget(self.tc_h)
        tc_pos.addStretch(1)
        form.addRow(self.tc_on)
        form.addRow("Start timecode", tc_row)
        form.addRow("Timecode position", tc_pos)
        note = QLabel("One timecode for the whole grid. It is the start value on the first frame of the "
                      "reference angle’s first file, and it keeps counting across spanned files. "
                      "Picture before that file shows a leading minus (−00:00:12:05), not a clamped zero.")
        note.setWordWrap(True)
        form.addRow(note)
        return box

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
            QWidget { font-size: 13px; }
            QGroupBox { font-weight: 600; }
            QPushButton { padding: 6px 10px; }
            QPushButton[ref="true"] { background: #8a5a00; color: white; font-weight: 600; }
            QTableWidget::item { padding: 2px 4px; }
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
        self.debug.setChecked(bool(s.get("debug", False)))
        self.cache.setChecked(bool(s.get("cache", True)))
        self.overrides.setText(s.get("overrides", ""))
        self.multiview.setChecked(bool(s.get("multiview", False)))
        self.preview.setChecked(bool(s.get("preview", False)))
        self.overlay_on.setChecked(bool(s.get("overlay_on", False)))
        self.overlay_text.setText(s.get("overlay_text", ""))
        self.overlay_v.setCurrentText(s.get("overlay_v", "top"))
        self.overlay_h.setCurrentText(s.get("overlay_h", "center"))
        self.overlay_size.setValue(int(s.get("overlay_size", 42)))
        self.tc_on.setChecked(bool(s.get("tc_on", False)))
        self.tc_start.setText(s.get("tc_start", "00:00:00:00"))
        self.tc_v.setCurrentText(s.get("tc_v", "bottom"))
        self.tc_h.setCurrentText(s.get("tc_h", "center"))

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
            "debug": self.debug.isChecked(),
            "cache": self.cache.isChecked(),
            "overrides": self.overrides.text().strip(),
            "multiview": self.multiview.isChecked(),
            "preview": self.preview.isChecked(),
            "overlay_on": self.overlay_on.isChecked(),
            "overlay_text": self.overlay_text.text(),
            "overlay_v": self.overlay_v.currentText(),
            "overlay_h": self.overlay_h.currentText(),
            "overlay_size": self.overlay_size.value(),
            "tc_on": self.tc_on.isChecked(),
            "tc_start": self.tc_start.text().strip() or "00:00:00:00",
            "tc_v": self.tc_v.currentText(),
            "tc_h": self.tc_h.currentText(),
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

    def _fill_folder_name(self) -> None:
        folder = self.folder_edit.text().strip()
        if folder:
            self.overlay_text.setText(Path(folder).name)
            self.overlay_on.setChecked(True)

    def set_folder(self, path: Path) -> None:
        """Used by tests and by the drop handler: point the window at a gig folder."""
        self.folder_edit.setText(str(path))
        self.output_touched = False
        self._load_folder(path)

    def _load_folder(self, path: Path, keep_ref=None) -> None:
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
            f"{len(angles)} angle(s), {cols}×{cols} grid. "
            + (f"Reference: folder {self.ref_number}." if self.ref_number else "Pick a reference.")
        )

    def _show_grid(self, angles) -> None:
        cols = 4 if len(angles) > 9 else 3
        slots = cols * cols
        for i, btn in enumerate(self.tiles):
            if i >= slots:
                btn.hide()
                continue
            btn.show()
            self.grid.addWidget(btn, i // cols, i % cols)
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
        text = self.overlay_text.text() if self.overlay_on.isChecked() else ""
        return MultiviewOptions(
            preview=self.preview.isChecked(),
            overlay_text=text,
            overlay_vpos=self.overlay_v.currentText(),
            overlay_hpos=self.overlay_h.currentText(),
            overlay_size=int(self.overlay_size.value()),
            timecode=self.tc_on.isChecked(),
            tc_start=self.tc_start.text().strip() or "00:00:00:00",
            tc_vpos=self.tc_v.currentText(),
            tc_hpos=self.tc_h.currentText(),
        )

    def _start(self, dry: bool) -> None:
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
            if self.tc_on.isChecked() and self.multiview.isChecked() and not dry:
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
        )
        self.worker.progressed.connect(self._on_progress)
        self.worker.succeeded.connect(self._on_success)
        self.worker.failed.connect(self._on_fail)
        self.worker.cancelled.connect(self._on_cancel)
        self.worker.start()

    def _set_busy(self, busy: bool) -> None:
        self.dry_btn.setEnabled(not busy)
        self.sync_btn.setEnabled(not busy)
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
        colors = {"OK": "#1f7a3a", "LOW": "#8a6a00", "FLAG": "#9d2c2c", "SKIP": "#9d2c2c"}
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
