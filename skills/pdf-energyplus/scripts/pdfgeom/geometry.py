"""Turn a Building (rooms as plan polygons + heights) into typed 3D surfaces.

This surface list is the single source of truth: the epJSON writer and the 3D viewer
both read it.

Conventions
- Plan coordinates: x to the right of the sheet, y to the top of the sheet, metres.
- z = 0 is finished grade. Level.elevation is the finished floor height above grade.
- Vertices are counter-clockwise when viewed from outside the owning zone
  (EnergyPlus convention), so the right-hand-rule normal points outward.
- Azimuths are true compass bearings of the outward normal (0 = N, 90 = E).
"""

from __future__ import annotations

import math
import os
from dataclasses import dataclass, field, replace

from shapely import constrained_delaunay_triangles
from shapely.geometry import LineString, MultiPolygon, Point, Polygon, box
from shapely.geometry.polygon import orient as orient_polygon
from shapely.ops import split, unary_union

from .model import Building, ModelError, Room

TOL = 0.02  # m, adjacency tolerance
MIN_AREA = 0.05  # m2, surfaces smaller than this are dropped
BELOW_GRADE_LEVEL = -0.3  # m, levels whose floor is lower than this are basements
MAX_LEVEL_GAP = 1.0  # m, floor-to-floor gap still treated as contact (split levels)
NEAR_GRADE = 1.5  # m, uncovered floors up to this height sit on the foundation, higher ones are exposed


@dataclass
class Surface:
    id: str
    zone: str  # room id, "attic" or "crawlspace"
    room: str | None  # owning room (None for attic/crawlspace)
    level: str | None
    kind: str  # wall | floor | ceiling | roof | window | door | skylight
    category: str
    boundary: str  # outside | ground | adiabatic | zone | foundation (partly below grade)
    adjacent_zone: str | None
    vertices: list[tuple[float, float, float]]
    azimuth: float | None
    tilt: float
    parent: str | None = None
    other_side: str | None = None  # matching surface in the adjacent zone
    depth_below_grade: float = 0.0
    exposed_perimeter: float = 0.0
    edge: int | None = None
    area_factor: float = 1.0  # true/plan area ratio (sloped cathedral roofs drawn flat)
    label: str = ""
    children: list[str] = field(default_factory=list)
    tag: str = ""  # openings: suffix of the placeholder construction (e.g. a glazing type)
    transmittance: float = 0.0  # shading surfaces
    piece: bool = False  # side part of a transom split at a door jamb
    profile: list = field(default_factory=list)  # walls: [(t0, t1, z_top)] along the base from vertices[1]

    @property
    def area(self) -> float:
        return polygon_area_3d(self.vertices) * self.area_factor

    @property
    def net_area(self) -> float:
        return self.area - sum(self._child_areas)

    _child_areas: list[float] = field(default_factory=list, repr=False)


def polygon_area_3d(v) -> float:
    nx = ny = nz = 0.0
    for (x1, y1, z1), (x2, y2, z2) in zip(v, v[1:] + v[:1]):
        nx += (y1 - y2) * (z1 + z2)
        ny += (z1 - z2) * (x1 + x2)
        nz += (x1 - x2) * (y1 + y2)
    return 0.5 * math.sqrt(nx * nx + ny * ny + nz * nz)


def newell_normal(v):
    nx = ny = nz = 0.0
    for (x1, y1, z1), (x2, y2, z2) in zip(v, v[1:] + v[:1]):
        nx += (y1 - y2) * (z1 + z2)
        ny += (z1 - z2) * (x1 + x2)
        nz += (x1 - x2) * (y1 + y2)
    n = math.sqrt(nx * nx + ny * ny + nz * nz) or 1.0
    return nx / n, ny / n, nz / n


def plan_to_compass(b: Building, nx: float, ny: float) -> float:
    theta = math.degrees(math.atan2(nx, ny))  # clockwise from sheet-up
    return (b.plan_north_deg + theta) % 360.0


def orient(b: Building, verts) -> tuple[float | None, float]:
    nx, ny, nz = newell_normal(verts)
    tilt = math.degrees(math.acos(max(-1.0, min(1.0, nz))))
    az = None if math.hypot(nx, ny) < 1e-6 else plan_to_compass(b, nx, ny)
    return az, tilt


class _Ids:
    def __init__(self):
        self.n: dict[str, int] = {}

    def __call__(self, prefix: str) -> str:
        self.n[prefix] = self.n.get(prefix, 0) + 1
        return f"{prefix}{self.n[prefix]}"


def _intervals(seg: LineString, other: Polygon, tol=TOL):
    """Parameter intervals [t0, t1] (metres along seg) where seg coincides with an edge of `other`.

    Edges must be collinear (parallel and within `tol`); overlaps are exact, no buffering.
    """
    (x1, y1), (x2, y2) = seg.coords
    L = seg.length
    ux, uy = (x2 - x1) / L, (y2 - y1) / L
    out = []
    pts = list(other.exterior.coords)
    for (a0, b0), (a1, b1) in zip(pts, pts[1:]):
        d0 = abs((a0 - x1) * uy - (b0 - y1) * ux)  # perpendicular distances to seg's line
        d1 = abs((a1 - x1) * uy - (b1 - y1) * ux)
        if d0 > tol or d1 > tol:
            continue
        t0 = (a0 - x1) * ux + (b0 - y1) * uy
        t1 = (a1 - x1) * ux + (b1 - y1) * uy
        lo, hi = max(0.0, min(t0, t1)), min(L, max(t0, t1))
        if hi - lo > 2 * tol:
            out.append((lo, hi))
    return out


def _merge(iv):
    out = []
    for a, bb in sorted(iv):
        if out and a <= out[-1][1] + TOL:
            out[-1] = (out[-1][0], max(out[-1][1], bb))
        else:
            out.append((a, bb))
    return out


def _complement(iv, length):
    out, cur = [], 0.0
    for a, bb in _merge(iv):
        if a - cur > 2 * TOL:
            out.append((cur, a))
        cur = max(cur, bb)
    if length - cur > 2 * TOL:
        out.append((cur, length))
    return out


def _simple_parts(geom):
    """Split polygons with holes into simple polygons (EnergyPlus needs simple surfaces)."""
    if geom.is_empty:
        return []
    if isinstance(geom, MultiPolygon) or geom.geom_type == "GeometryCollection":
        out = []
        for g in geom.geoms:
            if g.geom_type in ("Polygon", "MultiPolygon"):
                out += _simple_parts(g)
        return out
    if geom.geom_type != "Polygon" or geom.area < MIN_AREA:
        return []
    if not geom.interiors:
        return [geom]
    hole = Polygon(geom.interiors[0])
    cx = hole.centroid.x
    minx, miny, maxx, maxy = geom.bounds
    cut = LineString([(cx, miny - 1), (cx, maxy + 1)])
    out = []
    for g in split(geom, cut).geoms:
        out += _simple_parts(g)
    return out


def _ring(poly: Polygon, z: float, up: bool):
    pts = list(poly.exterior.coords)[:-1]
    if not Polygon(pts).exterior.is_ccw:
        pts.reverse()
    if not up:
        pts.reverse()
    return [(x, y, z) for x, y in pts]


def _wall_verts(p1, p2, z0, z1):
    (x1, y1), (x2, y2) = p1, p2
    return [(x1, y1, z1), (x1, y1, z0), (x2, y2, z0), (x2, y2, z1)]


def _open_between(upper: Room, lower: Room) -> bool:
    """True when `upper` is the void over `lower` (no floor between them)."""
    below = upper.raw.get("open_below")
    return bool(below) and below in (lower.id, lower.split_of)


def _marks(seg: LineString, area) -> list[float]:
    """Distances along seg where the outline of `area` crosses it or has a corner on it."""
    line = area.boundary
    corners = [Point(c) for part in getattr(line, "geoms", [line]) for c in part.coords]
    hit = line.intersection(seg)
    corners += [Point(c) for g in getattr(hit, "geoms", [hit]) if not g.is_empty for c in g.coords]
    return [seg.project(p) for p in corners if seg.distance(p) < TOL]


def _nearest(marks: list[float], t: float) -> float:
    best = min(marks, key=lambda m: abs(m - t), default=t)
    return best if abs(best - t) < 0.15 else t


def _covered(seg: LineString, area) -> list[tuple[float, float]]:
    """Intervals (m along seg) where seg lies inside or on the boundary of `area` (a polygon union)."""
    if area is None or area.is_empty:
        return []
    inter = seg.intersection(area.buffer(TOL, join_style="mitre"))
    out = []
    L = seg.length
    marks = _marks(seg, area)
    for g in getattr(inter, "geoms", [inter]):
        if g.geom_type != "LineString" or g.length < 2 * TOL:
            continue
        t0, t1 = sorted(seg.project(Point(c)) for c in (g.coords[0], g.coords[-1]))
        # the buffer overshoots interior ends (by TOL, or more where the outline crosses at a skew); put them on
        # the point where the outline really meets the segment (segment ends stay exact)
        t0 = _nearest(marks, t0 + TOL) if t0 > TOL else 0.0
        t1 = _nearest(marks, t1 - TOL) if t1 < L - TOL else L
        if t1 - t0 > TOL:
            out.append((t0, t1))
    return _merge(out)


def _profile(seg: LineString, above, z_covered: float, z_open: float) -> list[tuple[float, float, float]]:
    """Top height along a wall: z_covered under a room above, z_open elsewhere."""
    L = seg.length
    cov = _covered(seg, above)
    prof = [(a, c, z_covered) for a, c in cov] + [(a, c, z_open) for a, c in _complement(cov, L)]
    prof.sort()
    merged: list[tuple[float, float, float]] = []
    for a, c, z in prof:
        if merged and abs(merged[-1][2] - z) < 1e-6 and abs(merged[-1][1] - a) < 1e-6:
            merged[-1] = (merged[-1][0], c, z)
        else:
            merged.append((a, c, z))
    if merged:  # snap ends so the profile spans exactly [0, L]
        merged[0] = (0.0, merged[0][1], merged[0][2])
        merged[-1] = (merged[-1][0], L, merged[-1][2])
    return merged or [(0.0, L, z_open)]


def _stepped_wall(p1, p2, z0, prof):
    """Wall polygon with a stepped top. The first four vertices are top-left, bottom-left, bottom-right,
    top-right, so vertices[1] and vertices[2] are always the base."""
    (x1, y1), (x2, y2) = p1, p2
    L = math.dist(p1, p2)
    ux, uy = (x2 - x1) / L, (y2 - y1) / L
    pt = lambda t, z: (x1 + ux * t, y1 + uy * t, z)  # noqa: E731
    top = []
    for a, c, z in reversed(prof):
        for q in (pt(c, z), pt(a, z)):
            if not top or math.dist(top[-1], q) > 1e-6:
                top.append(q)
    return [top[-1], (x1, y1, z0), (x2, y2, z0)] + top[:-1]


def _grade_breaks(p1, p2, grade) -> list[tuple[float, float, float, float]]:
    """Ground height along the wall base p1 -> p2 from the `grade` lines: [(t0, t1, zg0, zg1)], sorted.

    A grade line applies where it runs along the wall (within 0.5 m and parallel within about 5 degrees).
    Stretches without a grade line are absent (the ground is then at z = 0).
    """
    L = math.dist(p1, p2)
    ux, uy = (p2[0] - p1[0]) / L, (p2[1] - p1[1]) / L
    out = []
    for g in grade:
        for a, c, za, zc in zip(g["line"], g["line"][1:], g["z"], g["z"][1:]):
            ta, tc = ((q[0] - p1[0]) * ux + (q[1] - p1[1]) * uy for q in (a, c))
            da, dc = (abs((q[0] - p1[0]) * uy - (q[1] - p1[1]) * ux) for q in (a, c))
            if abs(tc - ta) < 1e-6 or max(da, dc) > 0.5 or abs(da - dc) > 0.09 * abs(tc - ta):
                continue
            if ta > tc:
                ta, tc, za, zc = tc, ta, zc, za
            lo, hi = 0.0 if ta < TOL else ta, L if tc > L - TOL else tc  # near a corner means on the corner
            if hi - lo > TOL:
                z = lambda t: za + (zc - za) * (t - ta) / (tc - ta)  # noqa: B023,E731
                out.append((lo, hi, z(lo), z(hi)))
    return sorted(out)


def _split_at_grade(p1, p2, z0, prof, grade):
    """Split a wall at the ground line. Returns [("outside" | "ground", vertices, base_length, z_top)] or
    None when no ground touches the wall. Pieces are convex: rectangles, trapezoids or triangles."""
    L = math.dist(p1, p2)
    brk = _grade_breaks(p1, p2, grade)
    if not any(max(zg0, zg1) > z0 + 0.01 for _, _, zg0, zg1 in brk):
        return None
    ux, uy = (p2[0] - p1[0]) / L, (p2[1] - p1[1]) / L
    pt = lambda t, z: (p1[0] + ux * t, p1[1] + uy * t, z)  # noqa: E731
    segs = brk + [(a, c, -1e3, -1e3) for a, c in _complement([(a, c) for a, c, _, _ in brk], L)]
    parts = []
    for ta, tc, z_top in prof:
        for a, c, ga, gc in sorted(segs):
            lo, hi = max(a, ta), min(c, tc)
            if hi - lo < TOL:
                continue
            zg = lambda t: ga + (gc - ga) * (t - a) / (c - a)  # noqa: B023,E731
            ts = [lo, hi]
            for lim in (z0, z_top):  # cut where the ground line crosses the floor or the wall top
                if (zg(lo) - lim) * (zg(hi) - lim) < 0:
                    ts.append(a + (lim - ga) * (c - a) / (gc - ga))
            ts.sort()
            for t0, t1 in zip(ts, ts[1:]):
                if t1 - t0 < TOL:
                    continue
                g0, g1 = (min(max(zg(t), z0), z_top) for t in (t0, t1))
                if parts and parts[-1][4] == z_top and abs(parts[-1][1] - t0) < 1e-6 and \
                        {round(v, 4) for v in (parts[-1][2], parts[-1][3], g0, g1)} in ({round(z0, 4)}, {round(z_top, 4)}):
                    parts[-1] = (parts[-1][0], t1, *parts[-1][2:])  # same all-above / all-below stretch
                else:
                    parts.append((t0, t1, g0, g1, z_top))
    out = []
    for t0, t1, g0, g1, z_top in parts:
        for bnd, (lo0, lo1, hi0, hi1) in (("outside", (g0, g1, z_top, z_top)), ("ground", (z0, z0, g0, g1))):
            v = [pt(t0, hi0), pt(t0, lo0), pt(t1, lo1), pt(t1, hi1)]
            ring = [q for i, q in enumerate(v) if math.dist(q, v[i - 1]) > 0.01]
            if len(ring) < 3 or polygon_area_3d(ring) < MIN_AREA:
                continue
            out.append((bnd, ring, t1 - t0 if len(ring) == 4 else 0.0, z_top))
    return out


def _is_convex(ring) -> bool:
    n = len(ring)
    for i in range(n):
        (ax, ay), (bx, by), (cx, cy) = ring[i - 1], ring[i], ring[(i + 1) % n]
        cr = (bx - ax) * (cy - by) - (by - ay) * (cx - bx)
        if cr < -1e-3 * max(math.dist(ring[i - 1], ring[i]) * math.dist(ring[i], ring[(i + 1) % n]), 1e-9):
            return False
    return True


def convex_parts(geom, min_area=0.2) -> list[Polygon]:
    """Convex pieces of a polygon (holes allowed): triangulate, then merge neighbours while convex.

    Do not join shades into one concave surface: EnergyPlus's shadow clipping assumes convex casting surfaces, and a
    concave overhang loses most of its shadow (checked with 25.2) with at most a non-convexity warning.
    """
    if geom.is_empty:
        return []
    if geom.geom_type != "Polygon":
        return [p for g in geom.geoms if g.geom_type in ("Polygon", "MultiPolygon") for p in convex_parts(g, min_area)]
    ccw = lambda p: list(orient_polygon(p).exterior.coords)[:-1]  # noqa: E731
    if not geom.interiors and _is_convex(ccw(geom)):
        return [geom] if geom.area >= min_area else []
    rings = [ccw(t) for t in constrained_delaunay_triangles(geom).geoms]
    key = lambda q: (round(q[0], 5), round(q[1], 5))  # noqa: E731
    merged = True
    while merged:
        merged = False
        best = None
        edges = {}
        for i, r in enumerate(rings):
            for j in range(len(r)):
                edges[(key(r[j]), key(r[(j + 1) % len(r)]))] = (i, j)
        for (a, c), (i, j) in edges.items():
            if (c, a) not in edges or edges[(c, a)][0] <= i:
                continue
            i2, j2 = edges[(c, a)]
            r1, r2 = rings[i], rings[i2]
            m = (r1[(j + 1) % len(r1):] + r1[:(j + 1) % len(r1)]) + \
                (r2[(j2 + 1) % len(r2):] + r2[:(j2 + 1) % len(r2)])[1:-1]
            if len(set(map(key, m))) == len(m) and _is_convex(m):
                ln = math.dist(a, c)
                if best is None or ln > best[0]:
                    best = (ln, i, i2, m)
        if best:
            _, i, i2, m = best
            rings = [r for n, r in enumerate(rings) if n not in (i, i2)] + [m]
            merged = True
    return [p for p in map(Polygon, rings) if p.area >= min_area]


def _merged_name(members: list[Surface], taken: set[str]) -> str:
    """Shared stem of the ids ("SF2_1", "SF2_transom" -> "SF2"); without one, the id of the largest member."""
    largest = max(members, key=lambda s: s.area).id
    names = [s.id for s in members if s.category == "window" and not s.piece]
    if len(names) < 2:
        return names[0] if names else largest
    stem = os.path.commonprefix(names)
    if stem and stem[-1].isdigit() and any(n[len(stem):len(stem) + 1].isdigit() for n in names):
        stem = stem.rstrip("0123456789")  # "W10", "W11" share no stem: do not cut inside a number
    stem = stem.rstrip("_-. ")
    return stem if len(stem) >= 2 and any(ch.isdigit() for ch in stem) and stem not in taken else largest


MULLION = 0.02  # m, wall kept between a door and glazing that was split at its jamb


def _split_transoms(surfaces: list[Surface], gap: float) -> list[str]:
    """Split a transom that runs over an opaque door and the sidelights beside it at the door jambs.

    Sidelights, door and one long transom frame a piece of wall, and SketchUp turns that piece into a new surface.
    After the split each side part merges with the sidelight below it and the middle part stays over the door.
    """
    done = []
    by_id = {s.id: s for s in surfaces}
    for host in [s for s in surfaces if s.kind == "wall" and len(s.children) > 2]:
        (x1, y1, _), (x2, y2, _) = host.vertices[1], host.vertices[2]
        L = math.hypot(x2 - x1, y2 - y1)
        ux, uy = (x2 - x1) / L, (y2 - y1) / L

        def bounds(s):
            t = [(x - x1) * ux + (y - y1) * uy for x, y, _ in s.vertices]  # noqa: B023
            z = [v[2] for v in s.vertices]
            return min(t), min(z), max(t), max(z)

        def rect(t0, z0, t1, z1):
            p, q = (x1 + ux * t0, y1 + uy * t0), (x1 + ux * t1, y1 + uy * t1)  # noqa: B023
            return [(*p, z1), (*p, z0), (*q, z0), (*q, z1)]

        for door in [by_id[c] for c in host.children if by_id[c].category == "door"]:
            d0, dz0, d1, dz1 = bounds(door)
            for tr in [by_id[c] for c in host.children if by_id[c].category == "window"]:
                t0, z0, t1, z1 = bounds(tr)
                if not (dz1 - 1e-4 <= z0 < dz1 + gap and t0 < d1 and t1 > d0):
                    continue
                left = right = None  # inner edges of the sidelights under the transom
                for s in [by_id[c] for c in host.children if by_id[c].category in ("window", "glass_door")]:
                    a0, _, a1, az1 = bounds(s)
                    if s is tr or not -1e-4 <= z0 - az1 < gap:
                        continue
                    if a1 <= d0 + 1e-4 and d0 - a1 < gap and a1 > t0:
                        left = max(left or t0, a1)
                    if a0 >= d1 - 1e-4 and a0 - d1 < gap and a0 < t1:
                        right = min(right or t1, a0)
                if left is None and right is None:
                    continue
                parts = []
                if left is not None:
                    parts.append(("_left", t0, min(left, d0 - MULLION)))
                if right is not None:
                    parts.append(("_right", max(right, d1 + MULLION), t1))
                for tag, a, c in parts:
                    if c - a < 0.05:
                        continue
                    new = replace(tr, id=tr.id + tag, vertices=rect(a, z0, c, z1), children=[], piece=True)
                    surfaces.append(new)
                    by_id[new.id] = new
                    host.children.append(new.id)
                tr.vertices = rect(d0 if left is not None else t0, z0, d1 if right is not None else t1, z1)
                host._child_areas = [by_id[c].area for c in host.children]
                done.append(tr.id)
    return done


def _merge_glazing(surfaces: list[Surface], gap: float, warns: list[str]) -> list[dict]:
    """Merge windows and glass doors of one wall that are less than `gap` apart into their bounding rectangle.

    The strips between them are mullions, so the rectangle is the overall (frame-to-frame) size that a
    whole-window U-factor refers to. Openings are never merged across an opaque door or past the wall outline.
    Subsurfaces that touch each other also break the host face in SketchUp-based editors.
    """
    out = []
    by_id = {s.id: s for s in surfaces}
    if gap <= 0:
        return out
    for tid in _split_transoms(surfaces, gap):
        warns.append(f"transom {tid} runs over a door and its sidelights: split at the door jambs, so that the "
                     "openings do not cut a piece out of the wall")
    by_id = {s.id: s for s in surfaces}
    for host in [s for s in surfaces if s.kind == "wall" and len(s.children) > 1]:
        (x1, y1, _), (x2, y2, _) = host.vertices[1], host.vertices[2]
        L = math.hypot(x2 - x1, y2 - y1)
        ux, uy = (x2 - x1) / L, (y2 - y1) / L
        flat = lambda v: [((x - x1) * ux + (y - y1) * uy, z) for x, y, z in v]  # noqa: B023,E731
        outline = Polygon(flat(host.vertices)).buffer(1e-4)
        kids = [by_id[c] for c in host.children]
        solid = [box(*Polygon(flat(s.vertices)).bounds) for s in kids if s.category == "door"]
        groups = [([s], box(*Polygon(flat(s.vertices)).bounds)) for s in kids
                  if s.category in ("window", "glass_door")]
        while True:
            best = None
            for i in range(len(groups)):
                for j in range(i + 1, len(groups)):
                    d = groups[i][1].distance(groups[j][1])
                    if d >= gap - 1e-6 or (best and d >= best[0]):
                        continue
                    r = box(*unary_union([groups[i][1], groups[j][1]]).bounds)
                    if not outline.covers(r) or any(r.intersection(q).area > 1e-4 for q in solid):
                        continue
                    best = (d, i, j, r)
            if not best:
                break
            _, i, j, r = best
            merged = (groups[i][0] + groups[j][0], r)
            groups = [g for n, g in enumerate(groups) if n not in (i, j)] + [merged]
        for a, ra in groups:
            for c, rc in groups:
                if a is not c and a[0].id < c[0].id and ra.distance(rc) < gap - 1e-6:
                    warns.append(f"openings {a[0].id} and {c[0].id} on {host.id} are closer than the merge distance "
                                 "but stay separate: the merged rectangle would cover an opaque door or leave the wall")
        for members, r in groups:
            if len(members) < 2:
                continue
            ids_ = {m.id for m in members}
            t0, z0, t1, z1 = r.bounds
            p = lambda t: (x1 + ux * t, y1 + uy * t)  # noqa: B023,E731
            before = sum(m.area for m in members)
            by_type: dict[str, float] = {}
            for m in members:
                by_type[m.tag] = by_type.get(m.tag, 0.0) + m.area
            keep = members[0]
            new_id = _merged_name(members, {s.id for s in surfaces} - ids_)
            keep.id = new_id
            keep.vertices = [(*p(t0), z1), (*p(t0), z0), (*p(t1), z0), (*p(t1), z1)]
            all_doors = all(m.category == "glass_door" for m in members)
            keep.kind, keep.category = "window", "glass_door" if all_doors else "window"
            keep.tag = max(by_type, key=by_type.get)
            keep.label = " + ".join(dict.fromkeys(m.label for m in members if m.label))
            gone = {id(m) for m in members[1:]}
            surfaces[:] = [s for s in surfaces if id(s) not in gone]
            host.children = [c for c in host.children if c not in ids_] + [new_id]
            by_id = {s.id: s for s in surfaces}
            host._child_areas = [by_id[c].area for c in host.children]
            rec = {"id": new_id, "wall": host.id, "merged": sorted(ids_), "area_m2": round(keep.area, 3),
                   "area_before_m2": round(before, 3)}
            if len(by_type) > 1:
                rec["area_by_construction_m2"] = {t or "(default)": round(v, 3) for t, v in by_type.items()}
            out.append(rec)
            if keep.area > 1.1 * before:
                warns.append(f"opening {new_id}: merging {', '.join(sorted(ids_))} adds "
                             f"{100 * (keep.area / before - 1):.0f}% glazed area (opaque wall inside the rectangle); "
                             "check it, or set merge_openings_within")
    return out


def _overlap_len(a: LineString, b: LineString, tol=TOL) -> float:
    """Length over which two segments are collinear and overlapping."""
    (x1, y1), (x2, y2) = a.coords
    L = a.length
    if L < 1e-9:
        return 0.0
    ux, uy = (x2 - x1) / L, (y2 - y1) / L
    (a0, b0), (a1, b1) = b.coords
    d0 = abs((a0 - x1) * uy - (b0 - y1) * ux)
    d1 = abs((a1 - x1) * uy - (b1 - y1) * ux)
    if d0 > tol or d1 > tol:
        return 0.0
    t0 = (a0 - x1) * ux + (b0 - y1) * uy
    t1 = (a1 - x1) * ux + (b1 - y1) * uy
    return max(0.0, min(L, max(t0, t1)) - max(0.0, min(t0, t1)))


def build(b: Building) -> dict:
    """Return {'surfaces': [...], 'zones': {...}, 'warnings': [...]}."""
    ids = _Ids()
    warns: list[str] = list(b.warnings)
    errs: list[str] = []
    surfaces: list[Surface] = []
    polys = {r.id: Polygon(r.polygon) for r in b.rooms}
    by_level: dict[str, list[Room]] = {}
    for r in b.rooms:
        by_level.setdefault(r.level, []).append(r)
    levels = b.levels
    level_idx = {lv.id: i for i, lv in enumerate(levels)}

    def add(**kw) -> Surface:
        s = Surface(**kw)
        s.azimuth, s.tilt = orient(b, s.vertices)
        surfaces.append(s)
        return s

    # overlap check
    for lid, rooms in by_level.items():
        for i, r1 in enumerate(rooms):
            if not polys[r1.id].is_valid:
                errs.append(f"room {r1.id}: polygon is self-intersecting")
            for r2 in rooms[i + 1:]:
                ov = polys[r1.id].intersection(polys[r2.id]).area
                if ov > MIN_AREA:
                    errs.append(f"rooms {r1.id} and {r2.id} overlap by {ov:.2f} m2 on level {lid}")
    if errs:
        raise ModelError(errs)

    def room_z0(r: Room) -> float:
        return r.floor_elevation if r.floor_elevation is not None else b.level(r.level).elevation

    def room_top(r: Room) -> float:
        return room_z0(r) + r.ceiling_height

    def _own_top(r: Room, q1, q2, above, z_next: float) -> float:
        """Top of room r just inside the wall q1-q2: the next floor if a room is above there, else its own ceiling."""
        if above is not None:
            L = math.dist(q1, q2)
            strip = LineString([q1, q2]).buffer(min(0.5, L / 4), cap_style=2).intersection(polys[r.id])
            if strip.area > 0 and strip.intersection(above).area > 0.5 * strip.area:
                return z_next
        return room_top(r)

    # ---------------- walls ----------------
    high_walls: set[str] = set()  # wall parts above a lower neighbour's roof
    for r in b.rooms:
        lv = b.level(r.level)
        below = lv.elevation < BELOW_GRADE_LEVEL
        up = levels[lv.index + 1] if lv.index + 1 < len(levels) else None
        above_union = unary_union([polys[o.id] for o in by_level.get(up.id, [])]) if up else None
        z0 = room_z0(r)
        z_open = z0 + r.ceiling_height
        z_next = max(lv.elevation + lv.floor_to_floor, z_open)  # underside of the next floor (band joist)
        has_above = above_union is not None and polys[r.id].intersection(above_union).area > MIN_AREA
        height = (z_next if has_above else z_open) - z0  # basement walls stay rectangular
        pts = r.polygon
        for ei, (p1, p2) in enumerate(zip(pts, pts[1:] + pts[:1])):
            seg = LineString([p1, p2])
            L = seg.length
            dx, dy = (p2[0] - p1[0]) / L, (p2[1] - p1[1]) / L
            shared = []
            for o in by_level[r.level]:
                if o.id == r.id:
                    continue
                for a, c in _intervals(seg, polys[o.id]):
                    m = (a + c) / 2
                    probe, far = (Point(p1[0] + dx * m + dy * d, p1[1] + dy * m - dx * d) for d in (0.005, 0.05))
                    # `far` bridges small drawing gaps, but in a narrow corner it can lie in the next room but one
                    if polys[o.id].contains(probe) or (polys[o.id].contains(far) and not any(
                            polys[n.id].contains(probe) for n in by_level[r.level] if n.id != r.id)):
                        shared.append((a, c, o))
            pieces = [(a, c, o) for a, c, o in shared] + [(a, c, None) for a, c in
                                                            _complement([(a, c) for a, c, _ in shared], L)]
            for a, c, o in sorted(pieces, key=lambda t: t[0]):
                q1 = (p1[0] + dx * a, p1[1] + dy * a)
                q2 = (p1[0] + dx * c, p1[1] + dy * c)
                if below:
                    prof = [(0.0, c - a, z0 + height)]
                else:
                    prof = _profile(LineString([q1, q2]), above_union, z_next, z_open)
                z_high = None  # top of the part above a lower neighbour's roof
                if o is not None and not below:
                    mine, theirs = _own_top(r, q1, q2, above_union, z_next), _own_top(o, q1, q2, above_union, z_next)
                    low = r if mine < theirs else o
                    if abs(mine - theirs) > 0.01 and low.ceiling == "flat_roof":  # under an attic there is no open air
                        prof = [(0.0, c - a, min(mine, theirs))]
                        z_high = mine if mine > theirs else None
                verts = _stepped_wall(q1, q2, z0, prof)
                sid = ids(f"{r.id}_wall")
                common = dict(id=sid, zone=r.id, room=r.id, level=r.level, kind="wall", vertices=verts,
                              azimuth=None, tilt=90.0, edge=ei, profile=prof)
                if z_high is not None:
                    hw = add(category="wall_exterior" if r.conditioned else "wall_garage_exterior"
                             if r.type == "garage" else "wall_basement", boundary="outside", adjacent_zone=None,
                             **{**common, "id": ids(f"{r.id}_wall"), "profile": [(0.0, c - a, z_high)],
                                "vertices": _wall_verts(q1, q2, prof[0][2], z_high)})
                    high_walls.add(hw.id)
                if o is None:
                    if not r.conditioned:
                        cat = "wall_garage_exterior" if r.type == "garage" else "wall_basement"
                    else:
                        cat = "wall_basement" if below else "wall_exterior"
                    pieces_z = _split_at_grade(q1, q2, z0, prof, b.grade) if b.grade and not below else None
                    if pieces_z:
                        for bnd, v, base_len, z_top in pieces_z:
                            add(category=cat if bnd == "outside" else "wall_below_grade", boundary=bnd,
                                adjacent_zone=None, **{**common, "id": sid if v is pieces_z[0][1] else
                                                       ids(f"{r.id}_wall"), "vertices": v,
                                                       "profile": [(0.0, base_len, z_top)] if base_len else []})
                        continue
                    s = add(category=cat, boundary="foundation" if cat == "wall_basement" else "outside",
                            adjacent_zone=None, **common)
                    if cat == "wall_basement":
                        s.depth_below_grade = min(height, max(0.0, -lv.elevation))
                elif r.conditioned == o.conditioned:
                    same_room = r.split_of is not None and r.split_of == o.split_of
                    add(category="open_boundary" if same_room else "wall_interior", boundary="adiabatic",
                        adjacent_zone=o.id, **common)
                elif not r.conditioned:
                    continue  # the conditioned room's wall is mirrored into this zone below
                else:
                    unc = o if not o.conditioned else r
                    cat = "wall_to_garage" if unc.type == "garage" else "wall_to_basement_unconditioned"
                    cond_room = r if r.conditioned else o
                    add(category=cat, boundary="zone", adjacent_zone=o.id, **common)

    # pair interzone walls
    zone_walls = [s for s in surfaces if s.kind == "wall" and s.boundary == "zone"]
    for s in zone_walls:
        if s.other_side:
            continue
        for t in zone_walls:
            if t is s or t.other_side or t.zone != s.adjacent_zone or t.adjacent_zone != s.zone:
                continue
            (a1, b1), (a2, b2) = (s.vertices[1][:2], s.vertices[2][:2]), (t.vertices[1][:2], t.vertices[2][:2])
            if math.dist(a1, b2) < 2 * TOL and math.dist(b1, a2) < 2 * TOL:
                s.other_side, t.other_side = t.id, s.id
                break
        if not s.other_side:
            # partial overlap: give the mirrored geometry to the other zone
            mirror = list(reversed(s.vertices))
            L = math.dist(s.vertices[1][:2], s.vertices[2][:2])
            t = add(id=ids(f"{s.adjacent_zone}_wall"), zone=s.adjacent_zone, room=s.adjacent_zone,
                    level=s.level, kind="wall", category=s.category, boundary="zone", adjacent_zone=s.zone,
                    vertices=mirror, azimuth=None, tilt=90.0,
                    profile=[(L - c, L - a, z) for a, c, z in reversed(s.profile)])
            s.other_side, t.other_side = t.id, s.id

    # ---------------- floors & ceilings ----------------
    attic_parts: list[tuple[Polygon, float, Room, Surface]] = []
    crawl_parts: list[tuple[Polygon, Surface, float]] = []
    fnd = b.foundation
    for r in b.rooms:
        lv = b.level(r.level)
        rp = polys[r.id]
        # only levels that touch vertically: an overhang above open air must not pair with a basement further down
        def touches(lo, hi):
            return hi.elevation - (lo.elevation + lo.floor_to_floor) < MAX_LEVEL_GAP

        below_rooms = [o for j in range(lv.index - 1, -1, -1) if touches(levels[j], lv)
                       for o in by_level.get(levels[j].id, [])]
        above_rooms = [o for j in range(lv.index + 1, len(levels)) if touches(lv, levels[j])
                       for o in by_level.get(levels[j].id, [])]
        z_floor, z_ceil = room_z0(r), room_top(r)

        # floors (nearest level first, then further down: split levels, partial basements)
        rest = rp
        for o in below_rooms:
            inter = rest.intersection(polys[o.id])
            for part in _simple_parts(inter):
                rest = rest.difference(part)
                if r.conditioned == o.conditioned:
                    add(id=ids(f"{r.id}_floor"), zone=r.id, room=r.id, level=r.level, kind="floor",
                        category="open_boundary" if _open_between(r, o) else "floor_interior",
                        boundary="adiabatic", adjacent_zone=o.id,
                        vertices=_ring(part, z_floor, up=False), azimuth=None, tilt=180.0)
                elif r.conditioned:
                    cat = "floor_over_garage" if o.type == "garage" else "floor_over_basement_unconditioned"
                    add(id=ids(f"{r.id}_floor"), zone=r.id, room=r.id, level=r.level, kind="floor",
                        category=cat, boundary="zone", adjacent_zone=o.id,
                        vertices=_ring(part, z_floor, up=False), azimuth=None, tilt=180.0)
                # else: unconditioned space over a conditioned room -> mirror of ceiling_to_garage, added below
        for part in _simple_parts(rest):
            ftype = r.floor
            if ftype == "auto":
                if z_floor < BELOW_GRADE_LEVEL:
                    ftype = "slab"
                elif z_floor <= NEAR_GRADE:  # e.g. main floor partly over a basement, rest on the foundation
                    ftype = {"slab": "slab", "crawlspace": "crawlspace", "exposed": "exposed",
                             "basement": "slab"}[fnd["type"]]
                else:
                    ftype = "exposed"
                    warns.append(f"room {r.id}: {part.area:.1f} m2 of floor has nothing below and is treated as "
                                 "exposed to outdoor air (cantilever / over a porch); set room.floor if not")
            if r.type == "garage" and z_floor <= NEAR_GRADE:  # an elevated parking deck can hang over open air
                ftype = "slab"
            if ftype == "slab":
                cat = "slab_garage" if r.type == "garage" else "slab"
                add(id=ids(f"{r.id}_slab"), zone=r.id, room=r.id, level=r.level, kind="floor", category=cat,
                    boundary="ground", adjacent_zone=None, vertices=_ring(part, z_floor, up=False), azimuth=None,
                    tilt=180.0)
            elif ftype == "crawlspace":
                fs = add(id=ids(f"{r.id}_floor"), zone=r.id, room=r.id, level=r.level, kind="floor",
                         category="floor_crawlspace", boundary="zone", adjacent_zone="crawlspace",
                         vertices=_ring(part, z_floor, up=False), azimuth=None, tilt=180.0)
                crawl_parts.append((part, fs, z_floor))
            else:
                add(id=ids(f"{r.id}_floor"), zone=r.id, room=r.id, level=r.level, kind="floor",
                    category="floor_exposed", boundary="outside", adjacent_zone=None,
                    vertices=_ring(part, z_floor, up=False), azimuth=None, tilt=180.0)

        # ceilings
        rest = rp
        for o in above_rooms:
            inter = rest.intersection(polys[o.id])
            for part in _simple_parts(inter):
                rest = rest.difference(part)
                if r.conditioned == o.conditioned:
                    add(id=ids(f"{r.id}_ceiling"), zone=r.id, room=r.id, level=r.level, kind="ceiling",
                        category="open_boundary" if _open_between(o, r) else "ceiling_interior",
                        boundary="adiabatic", adjacent_zone=o.id,
                        vertices=_ring(part, z_ceil, up=True), azimuth=None, tilt=0.0)
                elif r.conditioned and o.type == "garage":
                    add(id=ids(f"{r.id}_ceiling"), zone=r.id, room=r.id, level=r.level, kind="ceiling",
                        category="ceiling_to_garage", boundary="zone", adjacent_zone=o.id,
                        vertices=_ring(part, z_ceil, up=True), azimuth=None, tilt=0.0)
                # else: unconditioned room under a conditioned one -> mirror of floor_over_*, added below
        pitch = float(b.attic.get("roof_pitch", 6.0)) / 12.0
        for part in _simple_parts(rest):
            if r.ceiling == "attic":
                cat = "ceiling_garage" if r.type == "garage" else "ceiling_attic"
                cs = add(id=ids(f"{r.id}_ceiling"), zone=r.id, room=r.id, level=r.level, kind="ceiling",
                         category=cat, boundary="zone", adjacent_zone="attic", vertices=_ring(part, z_ceil, up=True),
                         azimuth=None, tilt=0.0)
                attic_parts.append((part, z_ceil, r, cs))
            else:
                cat = "roof_garage" if r.type == "garage" else ("roof_cathedral" if r.ceiling == "cathedral" else "roof_flat")
                s = add(id=ids(f"{r.id}_roof"), zone=r.id, room=r.id, level=r.level, kind="roof", category=cat,
                        boundary="outside", adjacent_zone=None, vertices=_ring(part, z_ceil, up=True), azimuth=None,
                        tilt=0.0)
                if r.ceiling == "cathedral":
                    s.area_factor = math.sqrt(1 + pitch * pitch)

    # ---------------- openings ----------------
    host_cats = {"wall_exterior", "wall_basement", "wall_garage_exterior", "wall_to_garage"}
    by_id = {s.id: s for s in surfaces}
    for o in b.openings:
        r = b.room(o.room)
        if o.kind == "skylight":
            hosts = [s for s in surfaces if s.room == r.id and s.kind == "roof"]
            if not hosts:
                errs.append(f"opening {o.id}: skylights need a room with a cathedral or flat ceiling (room {r.id})")
                continue
            host = max(hosts, key=lambda s: s.area)
            c = Polygon([v[:2] for v in host.vertices]).centroid
            cx, cy = (o.at if o.at else (c.x, c.y))
            z = host.vertices[0][2] + 0.001
            hw, hh = o.width / 2, o.height / 2
            rot = math.radians(float(o.raw.get("angle_deg") or 0.0))  # skylights square to a skewed wing
            co, si = math.cos(rot), math.sin(rot)
            verts = [(cx + dx * co - dy * si, cy + dx * si + dy * co, z)
                     for dx, dy in ((-hw, -hh), (hw, -hh), (hw, hh), (-hw, hh))]
            sk = add(id=o.id, zone=r.id, room=r.id, level=r.level, kind="skylight", category="skylight",
                     boundary=host.boundary, adjacent_zone=None, vertices=verts, azimuth=None, tilt=0.0,
                     parent=host.id, label=o.label)
            host.children.append(sk.id)
            host._child_areas.append(sk.area)
            continue
        # triangular remainders above a sloping grade cannot host an opening
        hosts = [s for s in surfaces if s.room == r.id and s.kind == "wall" and s.category in host_cats
                 and math.dist(s.vertices[1][:2], s.vertices[2][:2]) > 0.1 and s.profile]
        # a wall part above a lower roof takes the openings centred above that roof (clerestories), and no others
        mid = room_z0(r) + o.sill + o.height / 2
        hosts = [s for s in hosts if s.id not in high_walls or mid > s.vertices[1][2]]
        if o.edge is not None:
            rawp = r.raw_polygon
            if not 0 <= o.edge < len(rawp):
                errs.append(f"opening {o.id}: edge {o.edge} out of range for room {r.id} ({len(rawp)} edges)")
                continue
            eseg = LineString([rawp[o.edge], rawp[(o.edge + 1) % len(rawp)]])
            hosts = [s for s in hosts if _overlap_len(LineString([s.vertices[1][:2], s.vertices[2][:2]]), eseg) > 0.05]
            if not hosts:
                errs.append(f"opening {o.id}: edge {o.edge} of room {r.id} (as written) has no exterior or garage "
                            "wall; use 'at' or check the edge index")
                continue
        if not hosts:
            errs.append(f"opening {o.id}: room {r.id} has no exterior or garage wall to host it")
            continue

        def dist(s):
            p = Point(o.at) if o.at else None
            return LineString([s.vertices[1][:2], s.vertices[2][:2]]).distance(p) if p else -LineString(
                [s.vertices[1][:2], s.vertices[2][:2]]).length

        host = min(hosts, key=lambda s: (round(dist(s), 3), s.id not in high_walls))
        if o.at is not None and dist(host) > 1.0:
            errs.append(f"opening {o.id}: 'at' point is {dist(host):.2f} m from the nearest exterior wall of "
                        f"room {r.id}; check the coordinates")
            continue
        if not r.conditioned and host.category == "wall_to_garage" and host.other_side:
            # a door between garage and house entered on the garage: host it on the conditioned wall
            host = by_id[host.other_side]
            warns.append(f"opening {o.id}: entered on {r.id}, placed on the house side ({host.room})")
            r = b.room(host.room)
        base = LineString([host.vertices[1][:2], host.vertices[2][:2]])
        L = base.length
        margin = 0.01
        if o.width > L - 2 * margin:
            errs.append(f"opening {o.id}: width {o.width:.2f} m does not fit on wall {host.id} ({L:.2f} m)")
            continue
        t = base.project(Point(o.at)) if o.at else L / 2
        t = min(max(t, o.width / 2 + margin), L - o.width / 2 - margin)
        z0 = room_z0(b.room(host.room))  # sills are measured from the room floor
        a_, c_ = t - o.width / 2, t + o.width / 2
        tops = [z for pa_, pc_, z in (host.profile or [(0.0, L, host.vertices[0][2])]) if pc_ > a_ and pa_ < c_]
        z1 = min(tops) if tops else host.vertices[0][2]
        bot = z0 + o.sill
        top = bot + o.height
        if top > z1 - margin:
            warns.append(f"opening {o.id}: head at {top - z0:.2f} m exceeds wall height {z1 - z0:.2f} m; lowered to fit")
            top = z1 - margin
            bot = max(z0 + margin if o.kind == "window" else z0, top - o.height)
        zga, zgc = host.vertices[1][2], host.vertices[2][2]  # wall base: the floor, or the ground above it
        zg = max(zga + (zgc - zga) * q / L for q in (a_, c_))
        if host.boundary == "outside" and bot < zg - 1e-6:
            if zg - bot > 0.02:
                warns.append(f"opening {o.id}: sill is {zg - bot:.2f} m below the lower roof beside wall {host.id}; "
                             "raised to the roof. Check the sill and the roof height" if host.id in high_walls else
                             f"opening {o.id}: sill is {zg - bot:.2f} m below the ground line of wall {host.id}; "
                             "raised to the ground. Check the grade line and the sill")
            bot = zg
        (x1, y1), (x2, y2) = base.coords
        ux, uy = (x2 - x1) / L, (y2 - y1) / L
        a, c = t - o.width / 2, t + o.width / 2
        pa, pc = (x1 + ux * a, y1 + uy * a), (x1 + ux * c, y1 + uy * c)
        verts = [(pa[0], pa[1], top), (pa[0], pa[1], bot), (pc[0], pc[1], bot), (pc[0], pc[1], top)]
        kind = "door" if o.kind == "door" else "window"
        op = add(id=o.id, zone=r.id, room=r.id, level=r.level, kind=kind, category=o.kind, boundary=host.boundary,
                 adjacent_zone=host.adjacent_zone, vertices=verts, azimuth=None, tilt=90.0,
                 parent=host.id, label=o.label, tag=str(o.raw.get("construction") or ""))
        for other_id in host.children:
            other = next(s for s in surfaces if s.id == other_id)
            oa = LineString([other.vertices[1][:2], other.vertices[2][:2]])
            ob = LineString([pa, pc])
            if oa.buffer(0.001).intersection(ob).length > 0.01:
                zo = (other.vertices[1][2], other.vertices[0][2])
                if not (top <= zo[0] + 1e-3 or bot >= zo[1] - 1e-3) and "door" in (other.category, op.category):
                    errs.append(f"openings {other.id} and {o.id} overlap on wall {host.id}")  # glazing is merged below
        host.children.append(op.id)
        host._child_areas.append(op.area)

    merged = _merge_glazing(surfaces, b.merge_gap, warns)
    glazed = [s for s in surfaces if s.category in ("window", "glass_door") and s.parent]
    for i, s in enumerate(glazed):  # only possible when merging is off or was blocked
        for x in glazed[i + 1:]:
            if x.parent == s.parent:
                ls, lx = (LineString([q.vertices[1][:2], q.vertices[2][:2]]) for q in (s, x))
                dz = min(s.vertices[0][2], x.vertices[0][2]) - max(s.vertices[1][2], x.vertices[1][2])
                if dz > 1e-3 and ls.buffer(0.001).intersection(lx).length > 0.01:
                    errs.append(f"openings {s.id} and {x.id} overlap on wall {s.parent}")

    # split levels: exterior walls that actually touch a room on another level
    for w in [x for x in surfaces if x.kind == "wall" and x.boundary == "outside" and x.room]:
        (xa, ya, _), (xb, yb, _) = w.vertices[1], w.vertices[2]
        L = math.hypot(xb - xa, yb - ya)
        if L < 0.1:
            continue
        mx, my = (xa + xb) / 2 + (yb - ya) / L * 0.05, (ya + yb) / 2 - (xb - xa) / L * 0.05
        zw0, zw1 = w.vertices[1][2], max(v[2] for v in w.vertices)
        for x in b.rooms:
            if x.level == w.level or not polys[x.id].contains(Point(mx, my)):
                continue
            ov = min(zw1, room_top(x)) - max(zw0, room_z0(x))
            if ov > 0.5:
                warns.append(f"wall {w.id} ({w.room}) touches room {x.id} on level {x.level} over {ov:.1f} m of "
                             "height (split level); modelled as an exterior wall")
                break

    # ---------------- attic ----------------
    zones = {r.id: {"kind": "room", "conditioned": r.conditioned, "type": r.type, "level": r.level,
                    "floor_area": polys[r.id].area, "volume": polys[r.id].area * r.ceiling_height,
                    "open_below": bool(r.raw.get("open_below"))}
             for r in b.rooms}
    if attic_parts:
        # one attic zone per ceiling height (e.g. a one-storey wing next to a two-storey block);
        # the highest is "attic", the others "attic2", "attic3", ...
        clusters: list[list] = []
        for part in sorted(attic_parts, key=lambda t: -t[1]):
            for cl in clusters:
                if abs(cl[0] - part[1]) <= 0.3:
                    cl[1].append(part)
                    break
            else:
                clusters.append([part[1], [part]])
        for i, (_, parts) in enumerate(clusters):
            zid = "attic" if i == 0 else f"attic{i + 1}"
            base_z = max(z for _, z, _, _ in parts)
            foot = unary_union([p for p, _, _, _ in parts])
            for p, z, rr, cs in parts:
                f = add(id=ids(f"{zid}_floor"), zone=zid, room=None, level=None, kind="floor",
                        category="attic_floor", boundary="zone", adjacent_zone=rr.id, vertices=_ring(p, z, up=False),
                        azimuth=None, tilt=180.0)
                f.other_side, cs.other_side = cs.id, f.id
                cs.adjacent_zone = zid
            roof_surfs, gables, vol = _roof(b, foot, base_z, warns)
            for verts in roof_surfs:
                add(id=ids(f"{zid}_roof"), zone=zid, room=None, level=None, kind="roof", category="roof_attic",
                    boundary="outside", adjacent_zone=None, vertices=verts, azimuth=None, tilt=0.0)
            if gables:
                for verts in gables:
                    add(id=ids(f"{zid}_gable"), zone=zid, room=None, level=None, kind="wall",
                        category="wall_attic_gable", boundary="outside", adjacent_zone=None, vertices=verts,
                        azimuth=None, tilt=90.0)
            zones[zid] = {"kind": "attic", "conditioned": False, "type": "attic",
                          "floor_area": foot.area, "volume": vol}
        if len(clusters) > 1:
            warns.append(f"{len(clusters)} attic zones at different ceiling heights; walls of upper storeys above a "
                         "lower roof are treated as exterior walls (slightly conservative)")

    # ---------------- crawlspace ----------------
    if crawl_parts:
        depth = float(fnd.get("depth_below_grade", 0.0))
        foot = unary_union([p for p, _, _ in crawl_parts])
        z_top = max(z for _, _, z in crawl_parts)
        z_bot = -depth
        if z_top - z_bot < 0.1:
            errs.append(f"crawlspace height {z_top - z_bot:.2f} m: check the floor elevation and "
                        "foundation.depth_below_grade")
        basement = unary_union([polys[x.id] for x in b.rooms if room_z0(x) < BELOW_GRADE_LEVEL])
        per = 0.0
        for poly in _simple_parts(foot) if foot.geom_type != "Polygon" or foot.interiors else [foot]:
            ring = list(poly.exterior.coords)[:-1]
            if not Polygon(ring).exterior.is_ccw:
                ring.reverse()
            for p1, p2 in zip(ring, ring[1:] + ring[:1]):
                if math.dist(p1, p2) < 2 * TOL:
                    continue
                seg = LineString([p1, p2])
                keep = _complement(_covered(seg, basement), seg.length) if not basement.is_empty else [(0, seg.length)]
                ux, uy = (p2[0] - p1[0]) / seg.length, (p2[1] - p1[1]) / seg.length
                for a, c in keep:  # the stretch along a basement is that basement's foundation wall
                    q1, q2 = (p1[0] + ux * a, p1[1] + uy * a), (p1[0] + ux * c, p1[1] + uy * c)
                    s = add(id=ids("crawl_wall"), zone="crawlspace", room=None, level=None, kind="wall",
                            category="wall_crawlspace", boundary="foundation", adjacent_zone=None,
                            vertices=_wall_verts(q1, q2, z_bot, z_top), azimuth=None, tilt=90.0)
                    s.depth_below_grade = depth
                    per += c - a
        for p, fs, zf in crawl_parts:
            c = add(id=ids("crawl_ceiling"), zone="crawlspace", room=None, level=None, kind="ceiling",
                    category="crawl_ceiling", boundary="zone", adjacent_zone=fs.zone,
                    vertices=_ring(p, zf, up=True), azimuth=None, tilt=0.0)
            c.other_side, fs.other_side = fs.id, c.id
        for part in _simple_parts(foot) if (foot.geom_type != "Polygon" or foot.interiors) else [foot]:
            s = add(id=ids("crawl_floor"), zone="crawlspace", room=None, level=None, kind="floor",
                    category="slab_crawlspace", boundary="ground", adjacent_zone=None,
                    vertices=_ring(part, z_bot, up=False), azimuth=None, tilt=180.0)
        zones["crawlspace"] = {"kind": "crawlspace", "conditioned": False,
                               "type": fnd["type"], "floor_area": foot.area,
                               "volume": foot.area * (z_top - z_bot), "perimeter": per}

    # pair garage floors/ceilings (floor over garage, garage ceiling under room)
    for s in list(surfaces):
        if s.category in ("floor_over_garage", "floor_over_basement_unconditioned", "ceiling_to_garage") and not s.other_side:
            v = list(reversed(s.vertices))
            t = add(id=ids(f"{s.adjacent_zone}_{'ceiling' if s.kind == 'floor' else 'floor'}"), zone=s.adjacent_zone,
                    room=s.adjacent_zone, level=b.room(s.adjacent_zone).level,
                    kind="ceiling" if s.kind == "floor" else "floor", category=s.category, boundary="zone",
                    adjacent_zone=s.zone, vertices=v, azimuth=None, tilt=0.0)
            s.other_side, t.other_side = t.id, s.id

    # slab exposed perimeters: exterior wall length of the owning room on its level
    for s in surfaces:
        if s.category in ("slab", "slab_garage"):
            slab_poly = Polygon([v[:2] for v in s.vertices])
            per = 0.0
            for w in surfaces:
                if w.room == s.room and w.kind == "wall" and w.boundary in ("outside", "foundation"):
                    seg = LineString([w.vertices[1][:2], w.vertices[2][:2]])
                    per += seg.intersection(slab_poly.boundary.buffer(TOL)).length
            s.exposed_perimeter = per
        if s.category == "slab_crawlspace":
            s.exposed_perimeter = zones["crawlspace"]["perimeter"]

    # ---------------- shading ----------------
    for sh in b.shading:
        rings = [sh["vertices"]] if sh.get("vertices") else []
        if not rings:
            area = Polygon(sh["polygon"], sh["holes"])
            if not area.is_valid:
                errs.append(f"shading {sh['id']}: polygon is self-intersecting")
                continue
            for lid in sh["subtract_levels"]:  # keep only what overhangs the rooms of that level
                area = area.difference(unary_union([polys[r.id] for r in by_level.get(lid, [])]).buffer(
                    0.005, join_style="mitre"))
            area = area.buffer(-0.02, join_style="mitre").buffer(0.02, join_style="mitre")  # drop slivers
            area = area.simplify(0.02)
            rings = [_ring(p, sh["z"], up=True) for p in convex_parts(area)]
        for i, v in enumerate(rings, 1):
            s = add(id=f"{sh['id']}_{i}" if len(rings) > 1 else sh["id"], zone="", room=None, level=None,
                    kind="shading", category="shading", boundary="none", adjacent_zone=None, vertices=v,
                    azimuth=None, tilt=0.0, label=sh["src"])
            s.transmittance = sh["transmittance"]

    if errs:
        raise ModelError(errs)
    return {"merged_openings": merged, "surfaces": surfaces, "zones": zones, "warnings": warns}


# ---------------- roofs ----------------

def _rectangles(poly: Polygon):
    """Decompose a rectilinear polygon (axis-aligned edges) into non-overlapping rectangles."""
    coords = list(poly.exterior.coords)
    for (x1, y1), (x2, y2) in zip(coords, coords[1:]):
        if abs(x1 - x2) > 1e-3 and abs(y1 - y2) > 1e-3:
            return None
    xs = sorted({round(x, 3) for x, _ in coords})
    ys = sorted({round(y, 3) for _, y in coords})
    cells = [[poly.buffer(-1e-4).contains(Point((xs[i] + xs[i + 1]) / 2, (ys[j] + ys[j + 1]) / 2))
              for j in range(len(ys) - 1)] for i in range(len(xs) - 1)]
    used = [[False] * (len(ys) - 1) for _ in range(len(xs) - 1)]
    rects = []
    # greedy: largest-area rectangles first
    while True:
        best = None
        for i in range(len(xs) - 1):
            for j in range(len(ys) - 1):
                if not cells[i][j] or used[i][j]:
                    continue
                # grow in x then y
                for i2 in range(i, len(xs) - 1):
                    if not cells[i2][j] or used[i2][j]:
                        break
                    j2 = j
                    while j2 + 1 < len(ys) - 1 and all(cells[k][j2 + 1] and not used[k][j2 + 1] for k in range(i, i2 + 1)):
                        j2 += 1
                    area = (xs[i2 + 1] - xs[i]) * (ys[j2 + 1] - ys[j])
                    if best is None or area > best[0]:
                        best = (area, i, i2, j, j2)
        if best is None:
            break
        _, i, i2, j, j2 = best
        for a in range(i, i2 + 1):
            for c in range(j, j2 + 1):
                used[a][c] = True
        rects.append(box(xs[i], ys[j], xs[i2 + 1], ys[j2 + 1]))
    return rects


def _outward(verts, center):
    """Reverse vertex order if the polygon normal points toward `center` (x, y, z)."""
    nx, ny, nz = newell_normal(verts)
    cx = sum(v[0] for v in verts) / len(verts) - center[0]
    cy = sum(v[1] for v in verts) / len(verts) - center[1]
    cz = sum(v[2] for v in verts) / len(verts) - center[2]
    return verts if nx * cx + ny * cy + nz * cz >= 0 else list(reversed(verts))


def _roof(b: Building, foot, base_z: float, warns: list[str]):
    """Roof planes and gable walls above the attic footprint. Returns (roofs, gables, volume).

    Each roof section is a rectangle (from attic.roof_sections, or an automatic rectilinear
    decomposition of the attic footprint) roofed as hip (default), gable, shed or flat at a
    uniform pitch. Gable ends shared by two sections are omitted (they are inside the attic).
    """
    pitch = float(b.attic.get("roof_pitch", 6.0)) / 12.0
    sections = b.attic.get("roof_sections")
    rects = []
    if sections:
        for sec in sections:
            poly = Polygon(sec["polygon"])
            if poly.intersection(foot).area >= 0.5 * poly.area:
                rects.append((poly, sec.get("type", "hip"), sec.get("ridge")))
    else:
        for poly in getattr(foot, "geoms", [foot]):
            rr = _rectangles(poly.simplify(0.001))
            if rr is None:
                warns.append("attic footprint is not rectilinear; roof drawn as a flat plane at mid-rise "
                             "(set attic.roof_sections for a pitched roof)")
                rects.append((poly, "flat", None))
            else:
                rects += [(r, "hip", None) for r in rr]
    all_rects = [r for r, _, _ in rects]
    roofs, gables, vol = [], [], 0.0
    for poly, typ, ridge in rects:
        minx, miny, maxx, maxy = poly.bounds
        lx, ly = maxx - minx, maxy - miny
        is_rect = len(poly.exterior.coords) == 5 and abs(poly.area - lx * ly) < 1e-3
        if typ == "flat" or not is_rect:
            if typ != "flat":
                warns.append("roof section is not an axis-aligned rectangle; drawn flat at mid-rise")
            rise = min(lx, ly) / 2 * pitch
            roofs.append(_ring(poly, base_z + rise / 2, up=True))
            vol += poly.area * rise / 2
            continue
        along_x = (ridge == "x") if ridge else lx >= ly
        span = ly if along_x else lx
        rise = span / 2 * pitch
        zr = base_z + rise
        cx, cy = (minx + maxx) / 2, (miny + maxy) / 2
        ctr = (cx, cy, base_z + rise / 3)
        c00, c10, c11, c01 = (minx, miny, base_z), (maxx, miny, base_z), (maxx, maxy, base_z), (minx, maxy, base_z)
        planes, ends = [], []
        if typ == "gable":
            if along_x:
                r0, r1 = (minx, cy, zr), (maxx, cy, zr)
                planes += [[c00, c10, r1, r0], [c11, c01, r0, r1]]
                ends += [([c00, c01, r0], LineString([c00[:2], c01[:2]])), ([c10, c11, r1], LineString([c10[:2], c11[:2]]))]
            else:
                r0, r1 = (cx, miny, zr), (cx, maxy, zr)
                planes += [[c10, c11, r1, r0], [c01, c00, r0, r1]]
                ends += [([c00, c10, r0], LineString([c00[:2], c10[:2]])), ([c01, c11, r1], LineString([c01[:2], c11[:2]]))]
            vol += poly.area * rise / 2
        elif typ == "shed":
            top = base_z + span * pitch
            ctr = (cx, cy, base_z + span * pitch / 3)
            if along_x:  # slopes up toward +y
                h11, h01 = (maxx, maxy, top), (minx, maxy, top)
                planes.append([c00, c10, h11, h01])
                ends += [([c00, c01, h01], LineString([c00[:2], c01[:2]])),
                         ([c10, c11, h11], LineString([c10[:2], c11[:2]])),
                         ([c01, c11, h11, h01], LineString([c01[:2], c11[:2]]))]
            else:  # slopes up toward +x
                h10, h11 = (maxx, miny, top), (maxx, maxy, top)
                planes.append([c00, h10, h11, c01])
                ends += [([c00, c10, h10], LineString([c00[:2], c10[:2]])),
                         ([c01, c11, h11], LineString([c01[:2], c11[:2]])),
                         ([c10, c11, h11, h10], LineString([c10[:2], c11[:2]]))]
            vol += poly.area * span * pitch / 2
        else:  # hip
            half = span / 2
            if along_x:
                r0, r1 = (minx + half, cy, zr), (maxx - half, cy, zr)
            else:
                r0, r1 = (cx, miny + half, zr), (cx, maxy - half, zr)
            if math.dist(r0, r1) < 1e-3:
                apex = (cx, cy, zr)
                planes += [[c00, c10, apex], [c10, c11, apex], [c11, c01, apex], [c01, c00, apex]]
            elif along_x:
                planes += [[c00, c10, r1, r0], [c11, c01, r0, r1], [c10, c11, r1], [c01, c00, r0]]
            else:
                planes += [[c10, c11, r1, r0], [c01, c00, r0, r1], [c11, c01, r1], [c00, c10, r0]]
            vol += poly.area * rise / 3
        roofs += [_outward(v, ctr) for v in planes]
        for verts, base_line in ends:
            shared = any(o is not poly and base_line.intersection(o.boundary.buffer(TOL)).length > base_line.length * 0.5
                         for o in all_rects)
            if not shared:
                gables.append(_outward(verts, (cx, cy, base_z)))
    return roofs, gables, vol


def summarize(geo: dict) -> dict:
    """Areas by zone and category (m2), for QA and the takeoff table."""
    out: dict = {}
    for s in geo["surfaces"]:
        z = out.setdefault(s.zone, {})
        key = s.category
        z[key] = z.get(key, 0.0) + (s.net_area if s.kind in ("wall", "roof", "ceiling", "floor") else s.area)
    return out
