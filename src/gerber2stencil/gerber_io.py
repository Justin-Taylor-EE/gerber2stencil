"""Load Gerber / Excellon files and turn them into shapely geometry (millimetres)."""

from __future__ import annotations

import atexit
import math
import re
import shutil
import tempfile
import warnings
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

import shapely
from shapely.geometry import LineString, MultiPolygon, Point, Polygon
from shapely.ops import polygonize, unary_union

from gerbonara import ExcellonFile, GerberFile, LayerStack
from gerbonara import graphic_primitives as gp
from gerbonara.utils import MM

# Max deviation (mm) when turning arcs and circles into straight segments.
ARC_TOLERANCE = 0.005
CIRCLE_RES = 32  # quad_segs * 4 = segments per full circle for shapely buffers


@dataclass
class Hole:
    x: float
    y: float
    diameter: float
    plated: bool | None = None


@dataclass
class BoardData:
    """Everything the stencil builder needs, in millimetres."""

    top_paste: shapely.Geometry | None = None
    bottom_paste: shapely.Geometry | None = None
    outline: Polygon | None = None
    holes: list[Hole] = field(default_factory=list)
    sources: dict[str, str] = field(default_factory=dict)
    messages: list[str] = field(default_factory=list)


# --------------------------------------------------------------------------- primitives -> shapely

def _primitive_to_shape(prim) -> shapely.Geometry | None:
    q = CIRCLE_RES // 4
    if isinstance(prim, gp.Circle):
        if prim.r <= 0:
            return None
        return Point(prim.x, prim.y).buffer(prim.r, quad_segs=q)

    if isinstance(prim, gp.Line):
        if prim.width <= 0:
            return None
        if math.isclose(prim.x1, prim.x2) and math.isclose(prim.y1, prim.y2):
            return Point(prim.x1, prim.y1).buffer(prim.width / 2, quad_segs=q)
        return LineString([(prim.x1, prim.y1), (prim.x2, prim.y2)]).buffer(prim.width / 2, quad_segs=q)

    if isinstance(prim, gp.Arc):
        pts = _arc_points(prim)
        if prim.width <= 0 or len(pts) < 2:
            return None
        return LineString(pts).buffer(prim.width / 2, quad_segs=q)

    if isinstance(prim, (gp.Rectangle, gp.ArcPoly)):
        poly = prim.to_arc_poly().approximate_arcs(max_error=ARC_TOLERANCE)
        if len(poly.outline) < 3:
            return None
        shape = Polygon(poly.outline)
        if not shape.is_valid:
            shape = shapely.make_valid(shape)
        return shape

    return None


def _arc_points(arc: gp.Arc) -> list[tuple[float, float]]:
    """Points along a gerbonara Arc primitive, start to end."""
    r = math.dist((arc.cx, arc.cy), (arc.x1, arc.y1))
    a1 = math.atan2(arc.y1 - arc.cy, arc.x1 - arc.cx)
    a2 = math.atan2(arc.y2 - arc.cy, arc.x2 - arc.cx)
    if arc.clockwise:
        sweep = a1 - a2
        if sweep <= 1e-9:
            sweep += 2 * math.pi
        sweep = -sweep
    else:
        sweep = a2 - a1
        if sweep <= 1e-9:
            sweep += 2 * math.pi
    if r < 1e-9:
        return [(arc.x1, arc.y1)]
    # segment count so chord error stays under ARC_TOLERANCE
    step = 2 * math.acos(max(-1.0, min(1.0, 1 - ARC_TOLERANCE / r))) if r > ARC_TOLERANCE else math.pi / 4
    n = max(2, int(math.ceil(abs(sweep) / max(step, 1e-3))))
    return [(arc.cx + r * math.cos(a1 + sweep * i / n), arc.cy + r * math.sin(a1 + sweep * i / n)) for i in range(n + 1)]


def gerber_to_geometry(layer: GerberFile) -> shapely.Geometry:
    """Render a Gerber layer to a shapely (Multi)Polygon, honouring dark/clear polarity order."""
    result = Polygon()
    batch: list = []
    batch_dark = True

    def flush():
        nonlocal result, batch
        if not batch:
            return
        merged = unary_union(batch)
        result = result.union(merged) if batch_dark else result.difference(merged)
        batch = []

    for obj in layer.objects:
        for prim in obj.to_primitives(MM):
            shape = _primitive_to_shape(prim)
            if shape is None or shape.is_empty:
                continue
            if prim.polarity_dark != batch_dark:
                flush()
                batch_dark = prim.polarity_dark
            batch.append(shape)
    flush()
    return shapely.make_valid(result) if not result.is_valid else result


def outline_to_polygon(layer: GerberFile) -> Polygon | None:
    """Build the board shape from an outline / edge-cuts layer (lines and arcs drawn as a closed path)."""
    segments = []
    for obj in layer.objects:
        for prim in obj.to_primitives(MM):
            if isinstance(prim, gp.Line):
                segments.append(LineString([(prim.x1, prim.y1), (prim.x2, prim.y2)]))
            elif isinstance(prim, gp.Arc):
                pts = _arc_points(prim)
                if len(pts) >= 2:
                    segments.append(LineString(pts))
            elif isinstance(prim, (gp.ArcPoly, gp.Rectangle)):
                poly = prim.to_arc_poly().approximate_arcs(max_error=ARC_TOLERANCE)
                if len(poly.outline) >= 3:
                    segments.append(LineString(list(poly.outline) + [poly.outline[0]]))
    if not segments:
        return None

    # Snap tiny gaps between segment ends, then polygonize.
    merged = unary_union(segments)
    faces = list(polygonize(merged))
    if not faces:
        # Outline didn't close; fall back to the hull of everything drawn.
        return merged.convex_hull if merged.convex_hull.geom_type == "Polygon" else None

    # Even-odd: the largest face is the board, faces inside it that are cutouts
    # appear as separate faces; build board = largest minus contained ones not touching others.
    faces.sort(key=lambda p: p.area, reverse=True)
    board = Polygon(faces[0].exterior)
    for f in faces[1:]:
        if board.contains(f.representative_point()):
            # A face nested in another face with an odd depth is a cut-out.
            depth = sum(1 for g in faces if g is not f and g.area > f.area and g.contains(f.representative_point()))
            if depth % 2 == 1:
                board = board.difference(Polygon(f.exterior))
    if isinstance(board, MultiPolygon):
        board = max(board.geoms, key=lambda p: p.area)
    return board


def drill_holes(layer: ExcellonFile) -> list[Hole]:
    holes = []
    for obj in layer.objects:
        prims = list(obj.to_primitives(MM))
        for prim in prims:
            if isinstance(prim, gp.Circle):
                holes.append(Hole(prim.x, prim.y, 2 * prim.r, getattr(obj.aperture, "plated", None)))
                break  # slots are skipped: pegs only go into round holes
    return holes


# --------------------------------------------------------------------------- file discovery

ROLE_LABELS = {
    "top_paste": "Top paste",
    "bottom_paste": "Bottom paste",
    "outline": "Board outline",
}

# Fallback filename rules (case-insensitive), used when gerbonara's naming rules can't map the set.
# Covers KiCad, Altium/Protel, Eagle/Fusion, EasyEDA/JLC, DipTrace, Proteus, gEDA-style names.
_FALLBACK_RULES = {
    "top_paste": [r"\.(gtp|crc|tsp|stc|pst)$", r"(f[._-]?paste|top[._ -]?paste|paste[._ -]?top|tcream|"
                  r"toppastemask|toppaste|solderpaste[._-]?top|pastetop|smdmask[._-]?top|cream[._-]?top)"],
    "bottom_paste": [r"\.(gbp|crs|bsp|sts|psb)$", r"(b[._-]?paste|bot(tom)?[._ -]?paste|paste[._ -]?bot(tom)?|"
                     r"bcream|bottompastemask|solderpaste[._-]?bottom|pastebottom|cream[._-]?bot(tom)?)"],
    "outline": [r"\.(gko|gm1|gml|gm|oln|bor|dim|out|outline)$", r"(edge[._-]?cuts|board[._-]?outline|"
                r"outline|edges?|mechanical[._-]?1|dimension|profile|keep[._-]?out)"],
    "drills": [r"\.(drl|xln|exc|drd|tap|nc)$", r"(drill|pth|npth|holes?)[^/\\]*\.(txt|gbr)?$"],
}

_TEMP_DIRS: list[str] = []


def _cleanup_temp():
    for d in _TEMP_DIRS:
        shutil.rmtree(d, ignore_errors=True)


atexit.register(_cleanup_temp)


def _list_files(path: Path) -> list[Path]:
    """All files in a folder, or in a .zip (extracted to a temp folder kept until exit)."""
    if path.is_file() and path.suffix.lower() == ".zip":
        tmp = tempfile.mkdtemp(prefix="gerber2stencil_")
        _TEMP_DIRS.append(tmp)
        with zipfile.ZipFile(path) as z:
            for info in z.infolist():
                target = Path(tmp, info.filename).resolve()
                if not info.is_dir() and Path(tmp).resolve() in target.parents:  # no zip-slip
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(z.read(info))
        path = Path(tmp)
    if path.is_dir():
        return sorted(p for p in path.rglob("*") if p.is_file() and not p.name.startswith("."))
    return [path]


def _looks_like_excellon(p: Path) -> bool:
    try:
        head = p.read_text(errors="ignore")[:2000]
    except OSError:
        return False
    return "M48" in head and ("T1" in head or "T01" in head)


def _fallback_detect(files: list[Path]) -> dict:
    found: dict = {"top_paste": None, "bottom_paste": None, "outline": None, "drills": []}
    skip = re.compile(r"(drl_map|drill_map|\.gbrjob|\.pdf|\.png|\.svg|\.zip|\.pos|\.csv|\.rpt|readme)", re.I)
    for f in files:
        name = f.name.lower()
        if skip.search(name):
            continue
        for role, (ext_rule, name_rule) in _FALLBACK_RULES.items():
            hit = re.search(ext_rule, name) or re.search(name_rule, name)
            if not hit:
                continue
            if role == "drills":
                if _looks_like_excellon(f):
                    found["drills"].append(str(f))
            elif found[role] is None and not _looks_like_excellon(f):
                found[role] = str(f)
            break
    if not found["drills"]:  # e.g. Altium's plain .txt drill files
        found["drills"] = [str(f) for f in files if not skip.search(f.name) and f.suffix.lower() in (".txt", "")
                           and _looks_like_excellon(f)]
    return found


def autodetect(path: str | Path) -> dict:
    """Find paste / outline / drill files in a folder or .zip. Uses gerbonara's naming rules
    (KiCad, Altium, Eagle, EasyEDA, Allegro, gEDA, ...) and fills any gaps with filename/extension rules."""
    files = _list_files(Path(path))
    found: dict = {"top_paste": None, "bottom_paste": None, "outline": None, "drills": []}
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            stack = LayerStack.from_files(files, lazy=True)
        for role, key in (("top_paste", "top paste"), ("bottom_paste", "bottom paste"),
                          ("outline", "mechanical outline")):
            layer = stack.get(key)
            if layer is not None and getattr(layer, "original_path", None):
                found[role] = str(layer.original_path)
        found["drills"] = [str(d.original_path) for d in stack.drill_layers if getattr(d, "original_path", None)]
    except Exception:  # noqa: BLE001 - gerbonara gives up on small / unusual sets; use our rules
        pass
    fb = _fallback_detect(files)
    for role in ("top_paste", "bottom_paste", "outline"):
        found[role] = found[role] or fb[role]
    found["drills"] = found["drills"] or fb["drills"]
    return found


# --------------------------------------------------------------------------- top-level loader

def load_board(path: str | Path | None = None, overrides: dict[str, str | list[str] | None] | None = None) -> BoardData:
    """Load a board from a folder / zip (auto-detected) and/or explicit per-role file paths.

    overrides: {"top_paste": file, "bottom_paste": file, "outline": file, "drills": [files]}
    """
    files = dict(autodetect(path)) if path is not None else {}
    for k, v in (overrides or {}).items():
        if v:
            files[k] = v

    data = BoardData()
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        for role in ("top_paste", "bottom_paste", "outline"):
            f = files.get(role)
            if not f:
                continue
            layer = GerberFile.open(f)
            data.sources[role] = Path(f).name
            if role == "outline":
                data.outline = outline_to_polygon(layer)
            else:
                geom = gerber_to_geometry(layer)
                setattr(data, role, None if geom.is_empty else geom)
        drills = files.get("drills") or []
        drills = [drills] if isinstance(drills, str) else drills
        for f in drills:
            data.holes.extend(drill_holes(ExcellonFile.open(f)))
        if drills:
            data.sources["drills"] = ", ".join(Path(f).name for f in drills)

    if data.top_paste is None and data.bottom_paste is None:
        data.messages.append("No paste layer found. Pick the paste file by hand.")
    if data.outline is None:
        data.messages.append("No board outline found: the stencil will be sized from the paste pads and "
                             "corner brackets are disabled.")
    return data
