"""PySide6 desktop app: load Gerbers, tweak settings, preview the stencil in 3D, export STL."""

from __future__ import annotations

import dataclasses
import json
import os
import sys
import traceback
import warnings
from pathlib import Path

import numpy as np
from PySide6.QtCore import QEvent, QObject, QSettings, Qt, QTimer
from PySide6.QtGui import QAction
from PySide6.QtWidgets import (
    QAbstractSpinBox, QApplication, QButtonGroup, QCheckBox, QComboBox, QDoubleSpinBox, QFileDialog, QFormLayout,
    QFrame, QGroupBox, QHBoxLayout, QLabel, QListWidget, QListWidgetItem, QMainWindow, QMessageBox,
    QPlainTextEdit, QPushButton, QRadioButton, QScrollArea, QSpinBox, QSplitter, QTabWidget, QToolButton,
    QVBoxLayout, QWidget,
)

import pyvista as pv
from pyvistaqt import QtInteractor

from . import __version__
from .gerber_io import BoardData, load_board
from .stencil import StencilResult, StencilSettings, auto_pick_peg_holes, build_stencil, export_stl, _prism

STENCIL_COLOR = "#d9d9d9"
BOARD_COLOR = "#1f6f3a"
PEG_MIN_HOLE = 1.0  # only list holes at least this big as peg candidates


def _spin(value, lo, hi, step, decimals=2, suffix=" mm", special=None, fine_step=None, fine_decimals=None):
    """Double spin box. fine_step / fine_decimals are used in Advanced mode."""
    w = QDoubleSpinBox()
    w.setRange(lo, hi)
    w.setDecimals(max(decimals, fine_decimals or 0))  # keep precision so mode switches don't round values
    w.setSingleStep(step)
    w.setValue(value)
    w.setSuffix(suffix)
    w.setKeyboardTracking(False)
    w.setProperty("coarse", (step, decimals))
    w.setProperty("fine", (fine_step or step, fine_decimals or decimals))
    if special:
        w.setSpecialValueText(special)
    return w


class WheelGuard(QObject):
    """Stop the mouse wheel from changing spin boxes / combo boxes the user hasn't clicked into,
    so scrolling past a field never edits it by accident."""

    def eventFilter(self, obj, ev):
        if ev.type() == QEvent.Wheel and isinstance(obj, (QAbstractSpinBox, QComboBox)) and not obj.hasFocus():
            ev.ignore()
            return True
        return super().eventFilter(obj, ev)


class FileRow(QWidget):
    """Label showing the detected file for a role, plus a button to pick one by hand."""

    def __init__(self, title, on_pick, on_clear):
        super().__init__()
        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        self.label = QLabel("—")
        self.label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.label.setWordWrap(True)
        pick = QToolButton(text="…")
        pick.setToolTip(f"Choose the {title.lower()} file by hand")
        pick.clicked.connect(on_pick)
        clear = QToolButton(text="✕")
        clear.setToolTip("Go back to the auto-detected file")
        clear.clicked.connect(on_clear)
        lay.addWidget(self.label, 1)
        lay.addWidget(pick)
        lay.addWidget(clear)


def _tab_page(*widgets):
    """A tab page: widgets stacked at the top, in a scroll area only used on very small windows."""
    inner = QWidget()
    v = QVBoxLayout(inner)
    for w in widgets:
        v.addWidget(w)
    v.addStretch(1)
    scroll = QScrollArea()
    scroll.setWidgetResizable(True)
    scroll.setFrameShape(QFrame.NoFrame)
    scroll.setWidget(inner)
    return scroll


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle(f"gerber2stencil {__version__}")
        self.resize(1400, 900)
        self.qsettings = QSettings("gerber2stencil", "gerber2stencil")

        self.source_path: str | None = None
        self.overrides: dict = {}
        self.board: BoardData | None = None
        self.result: StencilResult | None = None
        self._loading_holes = False
        self._advanced_rows: list[tuple[QFormLayout, QWidget]] = []  # shown only in Advanced mode
        self._simple_rows: list[tuple[QFormLayout, QWidget]] = []    # shown only in Simple mode

        self.rebuild_timer = QTimer(self, singleShot=True, interval=250)
        self.rebuild_timer.timeout.connect(self.rebuild)

        # ---- left: files, mode switch, tabs, export
        controls = QWidget()
        controls.setMinimumWidth(390)
        controls.setMaximumWidth(520)
        cl = QVBoxLayout(controls)
        cl.addWidget(self._files_group())
        cl.addLayout(self._mode_bar())
        self.tabs = QTabWidget()
        self.tabs.addTab(_tab_page(self._stencil_group(), self._frame_group()), "Stencil")
        self.tabs.addTab(_tab_page(self._brackets_group(), self._pegs_group()), "Alignment")
        self.tabs.addTab(_tab_page(self._printer_group()), "Printer")
        cl.addWidget(self.tabs, 1)
        self.export_btn = QPushButton("Export STL…")
        self.export_btn.setMinimumHeight(36)
        self.export_btn.clicked.connect(self.export)
        self.export_btn.setEnabled(False)
        cl.addWidget(self.export_btn)

        # ---- right: 3D view + messages
        right = QWidget()
        rl = QVBoxLayout(right)
        bar = QHBoxLayout()
        self.view_print = QRadioButton("Print orientation")
        self.view_board = QRadioButton("On the board")
        self.view_print.setChecked(True)
        grp = QButtonGroup(self)
        grp.addButton(self.view_print)
        grp.addButton(self.view_board)
        self.view_print.toggled.connect(lambda: self.show_mesh(reset_camera=True))
        reset = QPushButton("Reset view")
        reset.clicked.connect(self.reset_camera)
        self.info = QLabel("")
        bar.addWidget(self.view_print)
        bar.addWidget(self.view_board)
        bar.addWidget(reset)
        bar.addStretch(1)
        bar.addWidget(self.info)
        rl.addLayout(bar)
        self.plotter = QtInteractor(right)
        self.plotter.set_background("#2b2d31", top="#4a4e57")
        self.plotter.add_axes()
        rl.addWidget(self.plotter.interactor, 1)
        self.messages = QPlainTextEdit(readOnly=True)
        self.messages.setMaximumHeight(130)
        rl.addWidget(self.messages)

        split = QSplitter()
        split.addWidget(controls)
        split.addWidget(right)
        split.setStretchFactor(1, 1)
        self.setCentralWidget(split)

        open_act = QAction("Open folder…", self, shortcut="Ctrl+O", triggered=self.open_folder)
        zip_act = QAction("Open .zip…", self, shortcut="Ctrl+Shift+O", triggered=self.open_zip)
        exp_act = QAction("Export STL…", self, shortcut="Ctrl+E", triggered=self.export)
        menu = self.menuBar().addMenu("&File")
        for a in (open_act, zip_act, exp_act):
            menu.addAction(a)

        # Fields only take wheel input once clicked into.
        self._wheel_guard = WheelGuard(self)
        for w in self.findChildren(QAbstractSpinBox) + self.findChildren(QComboBox):
            w.setFocusPolicy(Qt.StrongFocus)
            w.installEventFilter(self._wheel_guard)

        self._restore_settings()
        self.log("Open a Gerber folder or .zip to begin (File ▸ Open, or the buttons on the left).")

    # ------------------------------------------------------------------ UI groups

    def _row(self, form, label, widget, mode=None):
        """Add a form row; mode 'advanced' / 'simple' limits which mode shows it."""
        if label is None:
            form.addRow(widget)
        else:
            form.addRow(label, widget)
        if mode == "advanced":
            self._advanced_rows.append((form, widget))
        elif mode == "simple":
            self._simple_rows.append((form, widget))

    def _files_group(self):
        g = QGroupBox("Gerber files")
        f = QFormLayout(g)
        row = QHBoxLayout()
        b1 = QPushButton("Open folder…")
        b1.clicked.connect(self.open_folder)
        b2 = QPushButton("Open .zip…")
        b2.clicked.connect(self.open_zip)
        row.addWidget(b1)
        row.addWidget(b2)
        f.addRow(row)
        self.file_rows = {}
        for role, title in (("top_paste", "Top paste"), ("bottom_paste", "Bottom paste"),
                            ("outline", "Board outline"), ("drills", "Drill files")):
            r = FileRow(title, lambda _=False, ro=role: self.pick_override(ro),
                        lambda _=False, ro=role: self.clear_override(ro))
            self.file_rows[role] = r
            f.addRow(title, r)
        return g

    def _mode_bar(self):
        row = QHBoxLayout()
        row.addWidget(QLabel("Mode:"))
        self.mode_simple = QPushButton("Simple")
        self.mode_advanced = QPushButton("Advanced")
        grp = QButtonGroup(self)
        for b, tip in ((self.mode_simple, "The settings most boards need. Thickness is set in printer layers."),
                       (self.mode_advanced, "Every dimension, with finer steps and exact millimetre values.")):
            b.setCheckable(True)
            b.setToolTip(tip)
            grp.addButton(b)
            row.addWidget(b)
        grp.setExclusive(True)
        self.mode_simple.setChecked(True)
        self.mode_advanced.toggled.connect(self._mode_changed)
        row.addStretch(1)
        return row

    def _stencil_group(self):
        g = QGroupBox("Stencil")
        f = QFormLayout(g)
        self.bottom_side = QCheckBox("Bottom layer (mirrored)")

        # Simple: thickness = layers x layer height (Printer tab). Advanced: exact millimetres.
        self.layers = QSpinBox()
        self.layers.setRange(1, 20)
        self.layers.setValue(1)
        self.layers.setKeyboardTracking(False)
        self.layers.setToolTip("Stencil thickness in printer layers. Layer height is on the Printer tab.")
        self.layers_mm = QLabel()
        layers_row = QWidget()
        lr = QHBoxLayout(layers_row)
        lr.setContentsMargins(0, 0, 0, 0)
        lr.addWidget(self.layers, 1)
        lr.addWidget(self.layers_mm)
        self.thickness = _spin(0.20, 0.05, 2.0, 0.05, fine_step=0.01, fine_decimals=3)
        self.thickness.setToolTip("Sheet thickness = paste height.")

        self.tolerance = _spin(0.05, -0.5, 0.5, 0.05, fine_step=0.01, fine_decimals=3)
        self.tolerance.setToolTip("Grow (+) or shrink (−) every opening by this much on each side.\n"
                                  "FDM openings print slightly small, so a small positive value helps.")
        self.board_t = _spin(1.6, 0.2, 5.0, 0.1, fine_step=0.05)
        self.board_t.setToolTip("PCB thickness. Sets the default bracket depth and peg length.")
        self.border = _spin(15.0, 0.0, 100.0, 1.0, 1, fine_step=0.5, fine_decimals=2)
        self.border.setToolTip("How far the sheet extends past the board edge.")
        self.corner_r = _spin(3.0, 0.0, 50.0, 0.5, 1, fine_step=0.1, fine_decimals=2)

        self._row(f, None, self.bottom_side)
        self._row(f, "Thickness", layers_row, "simple")
        self._row(f, "Thickness", self.thickness, "advanced")
        self._row(f, "Opening tolerance", self.tolerance)
        self._row(f, "Board thickness", self.board_t)
        self._row(f, "Border", self.border, "advanced")
        self._row(f, "Sheet corner radius", self.corner_r, "advanced")
        return g

    def _frame_group(self):
        g = QGroupBox("Stiffening frame")
        g.setCheckable(True)
        g.setChecked(True)
        g.setToolTip("A rim on the board side, outside the board edge, that keeps a thin FDM sheet flat.")
        f = QFormLayout(g)
        self.frame_w = _spin(6.0, 1.0, 50.0, 0.5, 1, fine_step=0.1, fine_decimals=2)
        self.frame_h = _spin(1.0, 0.1, 5.0, 0.1, fine_step=0.05)
        self.frame_h.setToolTip("Kept below the board thickness so it never lifts the sheet off the board.")
        self.frame_note = QLabel("6 mm wide rim, 1 mm tall, outside the board edge.")
        self.frame_note.setWordWrap(True)
        self._row(f, None, self.frame_note, "simple")
        self._row(f, "Width", self.frame_w, "advanced")
        self._row(f, "Height", self.frame_h, "advanced")
        self.frame_group = g
        return g

    def _brackets_group(self):
        self.brackets = QGroupBox("Corner brackets")
        self.brackets.setCheckable(True)
        self.brackets.setChecked(True)
        self.brackets.setToolTip("L-shaped lips that hug the board corners, so the stencil drops into place.")
        f = QFormLayout(self.brackets)
        self.bracket_corners = QComboBox()
        self.bracket_corners.addItem("2 opposite corners", "opposite")
        self.bracket_corners.addItem("All 4 corners", "all")
        self.bracket_len = _spin(15.0, 3.0, 100.0, 1.0, 1, fine_step=0.5, fine_decimals=2)
        self.bracket_wall = _spin(2.0, 0.4, 10.0, 0.2, 1, fine_step=0.1, fine_decimals=2)
        self.bracket_clear = _spin(0.15, 0.0, 2.0, 0.05, fine_step=0.01, fine_decimals=3)
        self.bracket_clear.setToolTip("Gap between the bracket and the board edge.")
        self.bracket_depth = _spin(0.0, 0.0, 10.0, 0.1, special="= board thickness", fine_step=0.05)
        self._row(f, "Corners", self.bracket_corners)
        self._row(f, "Fit clearance", self.bracket_clear)
        self._row(f, "Leg length", self.bracket_len, "advanced")
        self._row(f, "Wall", self.bracket_wall, "advanced")
        self._row(f, "Depth", self.bracket_depth, "advanced")
        return self.brackets

    def _pegs_group(self):
        self.pegs = QGroupBox("Alignment pegs (into drill holes)")
        self.pegs.setCheckable(True)
        self.pegs.setChecked(False)
        f = QFormLayout(self.pegs)
        self.peg_clear = _spin(0.15, 0.0, 1.0, 0.05, fine_step=0.01, fine_decimals=3)
        self.peg_clear.setToolTip("The peg is this much smaller than the hole, per side.")
        self.peg_len = _spin(0.0, 0.0, 10.0, 0.1, special="= board thickness", fine_step=0.05)
        self.hole_list = QListWidget()
        self.hole_list.setMinimumHeight(160)
        self.hole_list.setToolTip("Tick the holes that should get a peg. Two far-apart holes are picked automatically.")
        self.hole_list.itemChanged.connect(self._hole_changed)
        auto = QPushButton("Auto-pick 2 holes")
        auto.clicked.connect(self.auto_pick_holes)
        self._row(f, "Fit clearance", self.peg_clear)
        self._row(f, "Peg length", self.peg_len, "advanced")
        self._row(f, None, self.hole_list)
        self._row(f, None, auto)
        return self.pegs

    def _printer_group(self):
        g = QGroupBox("Printer")
        f = QFormLayout(g)
        self.layer_h = _spin(0.20, 0.04, 0.60, 0.04, fine_step=0.01, fine_decimals=3)
        self.layer_h.setToolTip("Your slicer's layer height. In Simple mode, stencil thickness = layers × this.\n"
                                "Print the first layer at this height too.")
        self.min_opening = _spin(0.40, 0.0, 3.0, 0.05, fine_step=0.01, fine_decimals=3)
        self.min_opening.setToolTip("Openings narrower than this are flagged (red in the 'On the board' view).\n"
                                    "About your nozzle width for FDM.")
        hint = QLabel("FDM: 0.2 mm layers with a 0.4 mm nozzle is a good start. "
                      "Print a test stencil and tune the opening tolerance.")
        hint.setWordWrap(True)
        self._row(f, "Layer height", self.layer_h)
        self._row(f, "Min opening (warn)", self.min_opening)
        self._row(f, None, hint)
        return g

    # ------------------------------------------------------------------ mode

    @property
    def advanced(self) -> bool:
        return self.mode_advanced.isChecked()

    def _update_layers_label(self):
        self.layers.setSuffix(" layer" if self.layers.value() == 1 else " layers")
        self.layers_mm.setText(f"= {self.layers.value() * self.layer_h.value():.2f} mm")
        self.frame_note.setText(f"{self.frame_w.value():g} mm wide rim, {self.frame_h.value():g} mm tall, "
                                "outside the board edge. Sizes are in Advanced mode.")

    def _mode_changed(self, _=None, sync=True):
        adv = self.advanced
        if sync:
            if adv:   # carry the layer-based thickness over as exact millimetres
                self.thickness.setValue(self.layers.value() * self.layer_h.value())
            else:     # round the exact thickness to the nearest whole layer
                self.layers.setValue(max(1, round(self.thickness.value() / self.layer_h.value())))
        for form, w in self._advanced_rows:
            form.setRowVisible(w, adv)
        for form, w in self._simple_rows:
            form.setRowVisible(w, not adv)
        for sp in self.findChildren(QDoubleSpinBox):
            step, dec = sp.property("fine" if adv else "coarse")
            sp.setSingleStep(step)
            sp.setDecimals(dec) if adv else sp.setDecimals(max(dec, self._needed_decimals(sp.value())))
        self._update_layers_label()
        self.schedule_rebuild()

    @staticmethod
    def _needed_decimals(v):
        """Decimals needed to show v without rounding (so Simple mode never silently changes a value)."""
        for d in range(0, 4):
            if abs(round(v, d) - v) < 1e-9:
                return d
        return 3

    def _connect_all(self):
        for w in self.findChildren(QDoubleSpinBox):
            w.valueChanged.connect(self.schedule_rebuild)
        self.layers.valueChanged.connect(self._update_layers_label)
        self.layers.valueChanged.connect(self.schedule_rebuild)
        self.layer_h.valueChanged.connect(self._update_layers_label)
        self.frame_w.valueChanged.connect(self._update_layers_label)
        self.frame_h.valueChanged.connect(self._update_layers_label)
        self.bottom_side.toggled.connect(self.schedule_rebuild)
        self.frame_group.toggled.connect(self.schedule_rebuild)
        self.brackets.toggled.connect(self.schedule_rebuild)
        self.pegs.toggled.connect(self.schedule_rebuild)
        self.bracket_corners.currentIndexChanged.connect(self.schedule_rebuild)

    # ------------------------------------------------------------------ settings

    def current_settings(self) -> StencilSettings:
        peg_holes = [self.hole_list.item(i).data(Qt.UserRole) for i in range(self.hole_list.count())
                     if self.hole_list.item(i).checkState() == Qt.Checked]
        thickness = self.thickness.value() if self.advanced else self.layers.value() * self.layer_h.value()
        return StencilSettings(
            bottom_side=self.bottom_side.isChecked(),
            thickness=thickness,
            tolerance=self.tolerance.value(),
            min_opening=self.min_opening.value(),
            border=self.border.value(),
            sheet_corner_radius=self.corner_r.value(),
            frame=self.frame_group.isChecked(),
            frame_width=self.frame_w.value(),
            frame_height=self.frame_h.value(),
            board_thickness=self.board_t.value(),
            brackets=self.brackets.isChecked(),
            bracket_corners=self.bracket_corners.currentData(),
            bracket_length=self.bracket_len.value(),
            bracket_wall=self.bracket_wall.value(),
            bracket_clearance=self.bracket_clear.value(),
            bracket_depth=self.bracket_depth.value() or None,
            pegs=self.pegs.isChecked(),
            peg_holes=peg_holes,
            peg_clearance=self.peg_clear.value(),
            peg_length=self.peg_len.value() or None,
        )

    def _widgets_map(self):
        return {
            "thickness": self.thickness, "tolerance": self.tolerance, "min_opening": self.min_opening,
            "border": self.border, "sheet_corner_radius": self.corner_r, "frame_width": self.frame_w,
            "frame_height": self.frame_h, "board_thickness": self.board_t, "bracket_length": self.bracket_len,
            "bracket_wall": self.bracket_wall, "bracket_clearance": self.bracket_clear,
            "bracket_depth": self.bracket_depth, "peg_clearance": self.peg_clear, "peg_length": self.peg_len,
            "layer_height": self.layer_h,
        }

    def _restore_settings(self):
        try:
            saved = json.loads(self.qsettings.value("settings", "{}"))
        except (TypeError, ValueError):
            saved = {}
        for key, w in self._widgets_map().items():
            if saved.get(key) is not None:
                w.setValue(float(saved[key]))
        self.layers.setValue(int(saved.get("layers", 1)))
        self.frame_group.setChecked(saved.get("frame", True))
        self.brackets.setChecked(saved.get("brackets", True))
        self.pegs.setChecked(saved.get("pegs", False))
        idx = self.bracket_corners.findData(saved.get("bracket_corners", "opposite"))
        self.bracket_corners.setCurrentIndex(max(0, idx))
        (self.mode_advanced if saved.get("mode") == "advanced" else self.mode_simple).setChecked(True)
        self._mode_changed(sync=False)
        self._connect_all()

    def closeEvent(self, ev):
        d = dataclasses.asdict(self.current_settings())
        d.pop("peg_holes", None)
        d.pop("bottom_side", None)
        d["thickness"] = self.thickness.value()
        d.update(layers=self.layers.value(), layer_height=self.layer_h.value(),
                 mode="advanced" if self.advanced else "simple")
        self.qsettings.setValue("settings", json.dumps(d))
        if self.source_path:
            self.qsettings.setValue("last_dir", str(Path(self.source_path).parent))
        self.plotter.close()
        super().closeEvent(ev)

    # ------------------------------------------------------------------ loading

    def log(self, text):
        self.messages.appendPlainText(text)

    def _start_dir(self):
        return self.qsettings.value("last_dir", str(Path.home()))

    def open_folder(self):
        d = QFileDialog.getExistingDirectory(self, "Gerber folder", self._start_dir())
        if d:
            self.load(d)

    def open_zip(self):
        f, _ = QFileDialog.getOpenFileName(self, "Gerber .zip", self._start_dir(), "Zip archives (*.zip)")
        if f:
            self.load(f)

    def pick_override(self, role):
        if role == "drills":
            files, _ = QFileDialog.getOpenFileNames(self, "Drill files", self._start_dir(),
                                                    "Drill files (*.drl *.xln *.txt *.exc *.drd *.tap);;All files (*)")
            if not files:
                return
            self.overrides[role] = files
        else:
            f, _ = QFileDialog.getOpenFileName(self, "Gerber file", self._start_dir(), "All files (*)")
            if not f:
                return
            self.overrides[role] = f
        self.load(self.source_path)

    def clear_override(self, role):
        if self.overrides.pop(role, None) is not None:
            self.load(self.source_path)

    def load(self, path):
        if path is not None and path != self.source_path:
            self.overrides = {}
        self.source_path = path
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            self.board = load_board(path, self.overrides)
        except Exception as e:  # noqa: BLE001 - show any parser error to the user
            self.board = None
            self.log(f"Could not load {path}: {e}")
            traceback.print_exc()
            return
        finally:
            QApplication.restoreOverrideCursor()

        self.messages.clear()
        self.log(f"Loaded {path or 'hand-picked files'}")
        for role, row in self.file_rows.items():
            name = self.board.sources.get(role) or "not found"
            row.label.setText(("✎ " if role in self.overrides else "") + name)
        for m in self.board.messages:
            self.log("⚠ " + m)
        if self.board.top_paste is None and self.board.bottom_paste is not None:
            self.bottom_side.setChecked(True)
        self.bottom_side.setEnabled(self.board.bottom_paste is not None)
        if self.board.bottom_paste is None:
            self.bottom_side.setChecked(False)
        self._fill_holes()
        self.rebuild()
        self.reset_camera()

    def _fill_holes(self):
        self._loading_holes = True
        self.hole_list.clear()
        holes = self.board.holes if self.board else []
        picked = set(auto_pick_peg_holes(holes))
        order = sorted((i for i, h in enumerate(holes) if h.diameter >= PEG_MIN_HOLE),
                       key=lambda i: (-holes[i].diameter, holes[i].x, holes[i].y))
        for i in order:
            h = holes[i]
            item = QListWidgetItem(f"Ø {h.diameter:.2f} mm   at ({h.x:.2f}, {h.y:.2f})")
            item.setData(Qt.UserRole, i)
            item.setFlags(item.flags() | Qt.ItemIsUserCheckable)
            item.setCheckState(Qt.Checked if i in picked else Qt.Unchecked)
            self.hole_list.addItem(item)
        self._loading_holes = False

    def auto_pick_holes(self):
        self._fill_holes()
        self.schedule_rebuild()

    def _hole_changed(self, _item):
        if not self._loading_holes:
            self.schedule_rebuild()

    # ------------------------------------------------------------------ build + view

    def schedule_rebuild(self, *_):
        if self.board is not None:
            self.rebuild_timer.start()

    def rebuild(self):
        if self.board is None:
            return
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                self.result = build_stencil(self.board, self.current_settings())
        except Exception as e:  # noqa: BLE001
            self.result = None
            self.export_btn.setEnabled(False)
            self.plotter.clear_actors()
            self.log(f"✗ {e}")
            return
        self.export_btn.setEnabled(True)
        sx, sy, sz = self.result.size
        self.info.setText(f"{sx:.1f} × {sy:.1f} × {sz:.2f} mm   ·   {self.result.opening_count} openings")
        self.messages.clear()
        for w in self.result.warnings:
            self.log("⚠ " + w)
        if not self.result.warnings:
            self.log("✓ Stencil OK. The sheet prints flat on the bed; flip it over to use it.")
        self.show_mesh()

    def show_mesh(self, reset_camera=False):
        if self.result is None:
            return
        r = self.result
        on_board = self.view_board.isChecked()
        verts = r.use_vertices if on_board else r.vertices
        faces = np.hstack([np.full((len(r.faces), 1), 3), r.faces]).ravel()
        mesh = pv.PolyData(verts, faces)

        cam = None if reset_camera else self.plotter.camera_position
        self.plotter.clear_actors()
        self.plotter.add_mesh(mesh, color=STENCIL_COLOR, smooth_shading=False, specular=0.2,
                              opacity=0.85 if on_board else 1.0)

        if on_board:
            s = self.current_settings()
            if r.board_outline is not None:
                pcb = _prism(r.board_outline, -s.board_thickness, 0.0).to_mesh()
                pv_v = np.asarray(pcb.vert_properties)[:, :3]
                pv_f = np.hstack([np.full((len(pcb.tri_verts), 1), 3), np.asarray(pcb.tri_verts)]).ravel()
                self.plotter.add_mesh(pv.PolyData(pv_v, pv_f), color=BOARD_COLOR)
            for poly in r.small_openings:
                pts = np.asarray(poly.exterior.coords)
                pts = np.column_stack([pts[:, 0], pts[:, 1], np.full(len(pts), s.thickness + 0.01)])
                self.plotter.add_lines(pts, color="red", width=3, connected=True)

        if cam is not None and not reset_camera:
            self.plotter.camera_position = cam
        else:
            self.reset_camera()

    def reset_camera(self):
        # Low three-quarter view so sub-2 mm features (brackets, pegs, frame) read clearly.
        self.plotter.view_vector((-0.8, -0.95, 0.6), viewup=(0, 0, 1))
        self.plotter.reset_camera()
        self.plotter.camera.zoom(1.3)

    def export(self):
        if self.result is None:
            return
        side = "bottom" if self.bottom_side.isChecked() else "top"
        stem = Path(self.source_path).stem if self.source_path else "stencil"
        default = str(Path(self._start_dir()) / f"{stem}-{side}-stencil.stl")
        f, _ = QFileDialog.getSaveFileName(self, "Export STL", default, "STL files (*.stl)")
        if not f:
            return
        try:
            export_stl(self.result, f)
        except Exception as e:  # noqa: BLE001
            QMessageBox.critical(self, "Export failed", str(e))
            return
        self.log(f"Saved {f}")


def _selftest(app, w, gerbers, out_dir):
    """Hidden smoke test for packaged builds: gerber2stencil --selftest <gerbers> <out_dir>.
    Loads the board, renders both sides and views, exports STLs and writes report.txt."""
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    lines = []
    try:
        w.load(gerbers)
        lines.append(f"sources: {w.board.sources}")
        w.pegs.setChecked(True)
        for side in (False, True):
            if side and not w.bottom_side.isEnabled():
                continue
            w.bottom_side.setChecked(side)
            w.rebuild()
            name = "bottom" if side else "top"
            for view in (w.view_print, w.view_board):
                view.setChecked(True)
                w.show_mesh(reset_camera=True)
                for _ in range(10):
                    app.processEvents()
                w.plotter.screenshot(str(out / f"{name}_{'print' if view is w.view_print else 'board'}.png"))
            export_stl(w.result, str(out / f"{name}.stl"))
            lines.append(f"{name}: size={w.result.size} openings={w.result.opening_count} "
                         f"warnings={w.result.warnings}")
        lines.append("OK")
    except Exception:  # noqa: BLE001
        lines.append(traceback.format_exc())
    (out / "report.txt").write_text("\n".join(lines), encoding="utf-8")
    return 0 if lines[-1] == "OK" else 1


def main():
    app = QApplication(sys.argv)
    app.setApplicationName("gerber2stencil")
    w = MainWindow()
    w.show()
    if len(sys.argv) == 4 and sys.argv[1] == "--selftest":
        code = _selftest(app, w, sys.argv[2], sys.argv[3])
        w.plotter.close()
        os._exit(code)  # skip closeEvent so a test run never overwrites saved settings
    if len(sys.argv) > 1:
        w.load(sys.argv[1])
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
