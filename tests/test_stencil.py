"""End-to-end test on a tiny hand-written board: 30 x 20 mm outline, two pads, two holes."""

import trimesh

from gerber2stencil.gerber_io import load_board
from gerber2stencil.stencil import StencilSettings, build_stencil, export_stl

HEADER = "%FSLAX46Y46*%\n%MOMM*%\n%LPD*%\n"

PASTE = HEADER + """%ADD10R,1.000000X2.000000*%
%ADD11C,0.300000*%
D10*
X10000000Y10000000D03*
X20000000Y10000000D03*
D11*
X15000000Y10000000D03*
M02*
"""

OUTLINE = HEADER + """%ADD10C,0.100000*%
D10*
X0Y0D02*
X30000000Y0D01*
X30000000Y20000000D01*
X0Y20000000D01*
X0Y0D01*
M02*
"""

DRILL = """M48
METRIC
T1C3.000
%
G90
G05
T1
X3.0Y3.0
X27.0Y17.0
M30
"""


def make_board(tmp_path):
    (tmp_path / "test-F_Paste.gtp").write_text(PASTE)
    (tmp_path / "test-Edge_Cuts.gm1").write_text(OUTLINE)
    (tmp_path / "test-NPTH.drl").write_text(DRILL)
    return load_board(tmp_path)


def test_load(tmp_path):
    b = make_board(tmp_path)
    assert b.outline is not None and abs(b.outline.area - 600) < 1
    assert len(b.top_paste.geoms) == 3
    assert len(b.holes) == 2 and abs(b.holes[0].diameter - 3.0) < 1e-6


def test_build_and_export(tmp_path):
    b = make_board(tmp_path)
    s = StencilSettings(thickness=0.2, tolerance=0.1, border=10, pegs=True, peg_holes=[0, 1])
    r = build_stencil(b, s)
    assert r.opening_count == 3
    # 0.3 mm dot + 2*0.1 = 0.5 mm, still above the 0.4 mm warning
    assert not r.small_openings
    sx, sy, sz = r.size
    assert abs(sx - 50) < 0.01 and abs(sy - 40) < 0.01
    assert abs(sz - (0.2 + 1.6)) < 0.01           # sheet + brackets/pegs at board thickness
    assert r.vertices[:, 2].min() == 0.0
    out = tmp_path / "s.stl"
    export_stl(r, str(out))
    mesh = trimesh.load(out)
    assert mesh.is_watertight and mesh.volume > 0


def test_tolerance_and_small_warning(tmp_path):
    b = make_board(tmp_path)
    r = build_stencil(b, StencilSettings(tolerance=0.0, min_opening=0.4))
    assert len(r.small_openings) == 1   # the 0.3 mm dot
    assert any("narrower" in w for w in r.warnings)


def test_bottom_mirror(tmp_path):
    (tmp_path / "test-B_Paste.gbp").write_text(PASTE)
    b = make_board(tmp_path)
    r = build_stencil(b, StencilSettings(bottom_side=True))
    assert r.opening_count == 3


import pytest


@pytest.mark.parametrize("paste,outline,drill", [
    ("board.GTP", "board.GKO", "board-RoundHoles.TXT"),             # Altium
    ("board.crc", "board.gml", "board.drd"),                        # Eagle
    ("Gerber_TopPasteMaskLayer.GTP", "Gerber_BoardOutlineLayer.GKO", "Drill_NPTH_Through.DRL"),  # EasyEDA
    ("board.toppaste.ger", "board.boardoutline.ger", "board.xln"),  # Eagle CAM / generic
])
def test_other_cad_naming(tmp_path, paste, outline, drill):
    (tmp_path / paste).write_text(PASTE)
    (tmp_path / outline).write_text(OUTLINE)
    (tmp_path / drill).write_text(DRILL)
    b = load_board(tmp_path)
    assert b.top_paste is not None and len(b.top_paste.geoms) == 3, b.sources
    assert b.outline is not None, b.sources
    assert len(b.holes) == 2, b.sources


def test_zip(tmp_path):
    import zipfile
    z = tmp_path / "gerbers.zip"
    with zipfile.ZipFile(z, "w") as zf:
        zf.writestr("out/test-F_Paste.gtp", PASTE)
        zf.writestr("out/test-Edge_Cuts.gm1", OUTLINE)
        zf.writestr("out/test-PTH.drl", DRILL)
    b = load_board(z)
    assert b.top_paste is not None and b.outline is not None and len(b.holes) == 2
