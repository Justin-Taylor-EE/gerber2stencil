"""Turn board geometry into a printable 3D stencil (manifold mesh -> STL)."""

from __future__ import annotations

import itertools
import math
from dataclasses import dataclass, field

import numpy as np
import shapely
from shapely import affinity
from shapely.geometry import MultiPolygon, Point, Polygon, box
from shapely.ops import unary_union

import manifold3d as m3d

from .gerber_io import BoardData, Hole


# --------------------------------------------------------------------------- settings

@dataclass
class StencilSettings:
    """All sizes in millimetres. Defaults are tuned for FDM printing."""

    bottom_side: bool = False          # build the stencil for the bottom paste layer (mirrored)

    thickness: float = 0.20            # stencil sheet thickness (= paste height)
    tolerance: float = 0.05            # grow (+) or shrink (-) each opening, per side
    min_opening: float = 0.40          # openings narrower than this are flagged
    border: float = 15.0               # sheet margin around the board
    sheet_corner_radius: float = 3.0

    frame: bool = True                 # stiffening rim on the board side, outside the board edge
    frame_width: float = 6.0
    frame_height: float = 1.0

    board_thickness: float = 1.6

    brackets: bool = True              # L-shaped corner locators that hug the board edges
    bracket_corners: str = "opposite"  # "opposite" (2 corners) or "all" (4 corners)
    bracket_length: float = 15.0       # length of each L leg along the board edge
    bracket_wall: float = 2.0
    bracket_clearance: float = 0.15    # gap between bracket and board edge
    bracket_depth: float | None = None # how far brackets reach down; None = board thickness

    pegs: bool = False                 # pins that drop into chosen drill holes
    peg_holes: list[int] = field(default_factory=list)  # indices into BoardData.holes
    peg_clearance: float = 0.15        # peg is this much smaller than the hole, per side
    peg_length: float | None = None    # None = board thickness

    @property
    def effective_bracket_depth(self) -> float:
        return self.bracket_depth if self.bracket_depth else self.board_thickness

    @property
    def effective_peg_length(self) -> float:
        return self.peg_length if self.peg_length else self.board_thickness


@dataclass
class StencilResult:
    vertices: np.ndarray               # (n, 3) float, print orientation (sheet flat on the bed)
    faces: np.ndarray                  # (m, 3) int
    use_vertices: np.ndarray           # same mesh as placed on the board (board top at z = 0)
    board_outline: Polygon | None      # in "use" coordinates (mirrored for bottom side)
    small_openings: list[Polygon]
    opening_count: int
    warnings: list[str]

    @property
    def size(self) -> tuple[float, float, float]:
        ext = self.vertices.max(axis=0) - self.vertices.min(axis=0)
        return tuple(float(v) for v in ext)


# --------------------------------------------------------------------------- helpers

def _polygons(geom) -> list[Polygon]:
    if geom is None or geom.is_empty:
        return []
    if isinstance(geom, Polygon):
        return [geom]
    if hasattr(geom, "geoms"):
        return [p for g in geom.geoms for p in _polygons(g)]
    return []


def _cross_section(geom) -> m3d.CrossSection:
    contours = []
    for poly in _polygons(shapely.orient_polygons(geom, exterior_cw=False)):
        for ring in (poly.exterior, *poly.interiors):
            pts = np.asarray(ring.coords)[:-1, :2]
            if len(pts) >= 3:
                contours.append(pts)
    return m3d.CrossSection(contours) if contours else m3d.CrossSection()


def _prism(geom, z0: float, z1: float) -> m3d.Manifold:
    cs = _cross_section(geom)
    if cs.is_empty() or z1 <= z0:
        return m3d.Manifold()
    return m3d.Manifold.extrude(cs, z1 - z0).translate((0.0, 0.0, z0))


def _rounded_rect(minx, miny, maxx, maxy, r) -> Polygon:
    r = max(0.0, min(r, (maxx - minx) / 2 - 1e-3, (maxy - miny) / 2 - 1e-3))
    rect = box(minx + r, miny + r, maxx - r, maxy - r)
    return rect.buffer(r, quad_segs=8) if r > 0 else box(minx, miny, maxx, maxy)


def auto_pick_peg_holes(holes: list[Hole], min_diameter: float = 2.0) -> list[int]:
    """Pick the two holes >= min_diameter that are farthest apart (best rotational lock)."""
    cands = [i for i, h in enumerate(holes) if h.diameter >= min_diameter]
    if len(cands) < 2:
        return cands
    best = max(itertools.combinations(cands, 2),
               key=lambda ij: math.dist((holes[ij[0]].x, holes[ij[0]].y), (holes[ij[1]].x, holes[ij[1]].y)))
    return list(best)


# --------------------------------------------------------------------------- builder

def build_stencil(board: BoardData, s: StencilSettings) -> StencilResult:
    warn: list[str] = []

    paste = board.bottom_paste if s.bottom_side else board.top_paste
    if paste is None or paste.is_empty:
        raise ValueError(f"No {'bottom' if s.bottom_side else 'top'} paste layer loaded.")
    outline = board.outline
    holes = list(board.holes)

    # Bottom side: the board is flipped over (rotated about the Y axis) to print it, so mirror X.
    if s.bottom_side:
        ref = (outline or paste).centroid
        paste = affinity.scale(paste, -1, 1, origin=ref)
        if outline is not None:
            outline = affinity.scale(outline, -1, 1, origin=ref)
        holes = [Hole(2 * ref.x - h.x, h.y, h.diameter, h.plated) for h in holes]

    # ---- openings
    pads = _polygons(paste)
    grown = [p.buffer(s.tolerance, join_style="mitre", mitre_limit=2.0) if s.tolerance else p for p in pads]
    openings = unary_union([g for g in grown if not g.is_empty])
    opening_polys = _polygons(openings)
    raw_count = len(_polygons(unary_union(pads)))
    if len(opening_polys) < raw_count:
        warn.append(f"{raw_count - len(opening_polys)} pad openings merged with a neighbour at this tolerance. "
                    "Lower the tolerance to keep them separate.")
    small = [p for p in opening_polys if p.buffer(-s.min_opening / 2 + 1e-6).is_empty]
    if small:
        warn.append(f"{len(small)} openings are narrower than {s.min_opening:.2f} mm and may not print open.")

    # ---- sheet footprint
    ref_shape = outline if outline is not None else openings
    minx, miny, maxx, maxy = ref_shape.bounds
    sheet = _rounded_rect(minx - s.border, miny - s.border, maxx + s.border, maxy + s.border, s.sheet_corner_radius)

    parts: list[m3d.Manifold] = []
    sheet_with_holes = sheet.difference(openings)
    parts.append(_prism(sheet_with_holes, 0.0, s.thickness))

    # ---- stiffening frame (board side, outside the board). Kept below the board thickness so it
    # never lifts the sheet off the board, and on the board side so the sheet prints flat on the bed.
    if s.frame and s.frame_width > 0 and s.frame_height > 0:
        ring = sheet.difference(sheet.buffer(-s.frame_width, join_style="mitre"))
        keepout = ref_shape.envelope.buffer(2.0) if outline is not None else openings.envelope.buffer(2.0)
        ring = ring.difference(keepout)
        frame_h = s.frame_height
        if frame_h > s.board_thickness - 0.1:
            frame_h = max(0.0, s.board_thickness - 0.1)
            warn.append(f"Frame height reduced to {frame_h:.2f} mm so it stays below the board surface.")
        if not ring.is_empty and frame_h > 0:
            parts.append(_prism(ring, -frame_h, 0.0))
        else:
            warn.append("Frame skipped: the border is too small for it. Increase the border.")

    # ---- corner brackets (hang below the sheet, around the board edge)
    if s.brackets:
        if outline is None:
            warn.append("Corner brackets need a board outline. Skipped.")
        else:
            band = outline.buffer(s.bracket_clearance + s.bracket_wall, join_style="mitre").difference(
                outline.buffer(s.bracket_clearance, join_style="mitre"))
            L = s.bracket_length
            corners = [(minx, miny), (maxx, maxy)] if s.bracket_corners == "opposite" else \
                      [(minx, miny), (maxx, miny), (maxx, maxy), (minx, maxy)]
            pieces = []
            for cx, cy in corners:
                pad = s.bracket_clearance + s.bracket_wall + 1.0
                sx = 1 if cx == minx else -1
                sy = 1 if cy == miny else -1
                win = box(min(cx - sx * pad, cx + sx * L), min(cy - sy * pad, cy + sy * L),
                          max(cx - sx * pad, cx + sx * L), max(cy - sy * pad, cy + sy * L))
                piece = band.intersection(win)
                if not piece.is_empty:
                    pieces.append(piece)
                else:
                    warn.append(f"No board edge near corner ({cx:.1f}, {cy:.1f}); bracket skipped.")
            if pieces:
                brk = unary_union(pieces).intersection(sheet)
                parts.append(_prism(brk, -s.effective_bracket_depth, 0.0))
                if s.border < s.bracket_clearance + s.bracket_wall:
                    warn.append("Border is smaller than the bracket wall; brackets were clipped.")

    # ---- alignment pegs (drop into drill holes)
    if s.pegs:
        chosen = [holes[i] for i in s.peg_holes if 0 <= i < len(holes)]
        if not chosen:
            warn.append("Pegs are on but no holes are selected.")
        for h in chosen:
            d = h.diameter - 2 * s.peg_clearance
            if d < 0.6:
                warn.append(f"Hole at ({h.x:.1f}, {h.y:.1f}) is too small for a peg ({h.diameter:.2f} mm). Skipped.")
                continue
            length = s.effective_peg_length
            tip = min(0.4, length / 3)
            circle = Point(h.x, h.y).buffer(d / 2, quad_segs=12)
            body = _prism(circle, -(length - tip), 0.0)
            # scale_top scales about the origin, so build the tip at the origin and move it.
            cone = m3d.Manifold.extrude(_cross_section(Point(0, 0).buffer(d / 2, quad_segs=12)), tip,
                                        scale_top=(0.7, 0.7))
            cone = cone.mirror((0, 0, 1)).translate((h.x, h.y, -(length - tip)))
            parts.append(body + cone)
            if any(p.distance(Point(h.x, h.y)) < d / 2 for p in opening_polys):
                warn.append(f"Peg at ({h.x:.1f}, {h.y:.1f}) overlaps a paste opening.")

    solid = m3d.Manifold.batch_boolean(parts, m3d.OpType.Add)
    mesh = solid.to_mesh()
    use_v = np.asarray(mesh.vert_properties)[:, :3].astype(np.float64)
    faces = np.asarray(mesh.tri_verts).astype(np.int64)

    # Print orientation: flip upside down (rotate 180 deg about X) so the sheet lies flat on the bed
    # and the brackets/pegs point up. Then sit it on z = 0 and centre it.
    pv = use_v * np.array([1.0, -1.0, -1.0])
    pv -= np.array([(pv[:, 0].min() + pv[:, 0].max()) / 2, (pv[:, 1].min() + pv[:, 1].max()) / 2, pv[:, 2].min()])
    # Rotating 180 deg keeps winding valid (det = +1), so faces are reused.

    return StencilResult(
        vertices=pv, faces=faces, use_vertices=use_v,
        board_outline=outline, small_openings=small,
        opening_count=len(opening_polys), warnings=warn,
    )


def export_stl(result: StencilResult, path: str) -> None:
    import trimesh
    trimesh.Trimesh(vertices=result.vertices, faces=result.faces, process=False).export(path)
