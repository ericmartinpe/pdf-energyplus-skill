"""Split large non-convex rooms into nearly convex zones.

A room that turns corners (a commons that wraps around classrooms) is one well-mixed air volume in EnergyPlus:
sun from its south glazing also warms its north end. EnergyPlus also needs convex zones for the
FullInteriorAndExterior solar distribution. Such rooms are cut from their inside corners, preferring short cuts,
convex parts and parts with glazing on one side only. The cuts become `open_boundary` walls between the parts.
"""

from __future__ import annotations

import math
from dataclasses import replace

from shapely.geometry import LineString, Point, Polygon
from shapely.ops import split

CONVEXITY = 0.85  # area / area of the convex hull; rooms (and parts) at or above this are left alone
MIN_ROOM = 50.0  # m2, smaller rooms are not split
MIN_PART = 12.0  # m2
MAX_PARTS = 6
SNAP = 0.3  # m, a cut that ends this close to a corner ends on the corner
SAME = 0.05  # m, cuts of two floors that end this close to each other end on the same point
CLEAR = 0.1  # m, distance between a cut and a door or skylight, or a window it does not split
MIN_LITE = 0.3  # m, narrowest piece of a window split by a cut
FRAME = 0.02  # m, wall kept between a cut and the window beside it
EPS = 1e-6


def convexity(poly: Polygon) -> float:
    return poly.area / poly.convex_hull.area


def _edges(pts):
    return list(zip(pts, pts[1:] + pts[:1]))


def _on_wall(pts, at):
    """(wall point, unit direction, outward normal) of the wall of a counter-clockwise outline nearest to `at`."""
    a, c = min(_edges(pts), key=lambda e: LineString(e).distance(Point(at)))
    n = math.dist(a, c)
    u = ((c[0] - a[0]) / n, (c[1] - a[1]) / n)
    t = min(max((at[0] - a[0]) * u[0] + (at[1] - a[1]) * u[1], 0.0), n)
    return (a[0] + t * u[0], a[1] + t * u[1]), u, (u[1], -u[0])


def _exposure_mix(poly: Polygon, glass) -> float:
    """Glazed area that faces another way than the rest of its part (0 when all glazing faces one way)."""
    near = [(w, n) for p, n, w in glass if poly.distance(Point(p)) < 1e-4]
    return sum(w for w, _ in near) - math.hypot(sum(w * n[0] for w, n in near), sum(w * n[1] for w, n in near))


def _cost(parts, glass, total_glass, area, cut_length) -> float:
    hollow = sum(p.convex_hull.area - p.area for p in parts) / area
    mix = sum(_exposure_mix(p, glass) for p in parts) / total_glass if total_glass else 0.0
    return hollow + 0.25 * mix + 0.11 * cut_length / math.sqrt(area)


def _windows_cut(end, openings):
    """Number of windows a cut ending at this wall point splits, or None if it may not end there."""
    n = 0
    for line, glazed in openings:
        d = line.distance(Point(end))
        if d > (CLEAR if d > 1e-3 else 0) + EPS or line.length < EPS:
            continue
        t = line.project(Point(end))
        if d > 1e-3 or not glazed or min(t, line.length - t) < MIN_LITE:
            return None
        n += 1
    return n


def _cuts(poly: Polygon, targets, made, openings, solid):
    """Candidate straight cuts from the inside corners: along either wall, square to a facing wall, or to a corner."""
    pts = list(poly.exterior.coords)[:-1]
    reach = math.hypot(poly.bounds[2] - poly.bounds[0], poly.bounds[3] - poly.bounds[1]) + 1
    inner = poly.buffer(-1e-4)
    corners = pts + [t for t in targets if poly.exterior.distance(Point(t)) < EPS]
    for i, r in enumerate(pts):
        a, c = pts[i - 1], pts[(i + 1) % len(pts)]
        if (r[0] - a[0]) * (c[1] - r[1]) - (r[1] - a[1]) * (c[0] - r[0]) >= -1e-9:
            continue  # not an inside corner
        dirs = [(r[0] - a[0], r[1] - a[1]), (r[0] - c[0], r[1] - c[1])]
        for p, q in _edges(pts):
            n = (q[1] - p[1], p[0] - q[0])
            dirs += [n, (-n[0], -n[1])]
        ends = []
        for dx, dy in dirs:
            n = math.hypot(dx, dy)
            u = (dx / n, dy / n)
            ray = LineString([(r[0] + u[0] * 1e-3, r[1] + u[1] * 1e-3), (r[0] + u[0] * reach, r[1] + u[1] * reach)])
            if not poly.contains(Point(r[0] + u[0] * 0.01, r[1] + u[1] * 0.01)):
                continue
            hit = ray.intersection(poly.exterior)
            hits = [g.coords[0] for g in getattr(hit, "geoms", [hit]) if not g.is_empty]
            if hits:
                e = min(hits, key=lambda q: math.dist(q, r))
                same = [q for q in made if math.dist(q, e) < SAME and poly.exterior.distance(Point(q)) < EPS]
                if same:
                    ends.append(min(same, key=lambda q: math.dist(q, e)))  # noqa: B023
                    continue
                near = min(corners, key=lambda q: math.dist(q, e))
                ends.append(near if math.dist(near, e) < SNAP else e)
        for e in ends + corners:
            crossed = 0 if e in pts else _windows_cut(e, openings)
            if crossed is None:
                continue
            line = LineString([r, e]) if math.dist(r, e) > SNAP else None
            if line is None or line.intersection(inner).length < line.length - 0.05 or \
                    not poly.buffer(EPS).covers(line) or any(line.distance(g) < CLEAR for g in solid):
                continue
            stubs = sum(EPS < math.dist(q, w) < SNAP for q in pts for w in (r, e))  # leaves a tiny piece of wall
            yield line, crossed + stubs


def _divide(poly: Polygon, line: LineString) -> list[Polygon]:
    (x0, y0), (x1, y1) = line.coords
    n = line.length
    ux, uy = (x1 - x0) / n * 1e-5, (y1 - y0) / n * 1e-5
    parts = [g for g in split(poly, LineString([(x0 - ux, y0 - uy), (x1 + ux, y1 + uy)])).geoms if g.area > 1e-3]
    known = list(line.coords) + list(poly.exterior.coords)
    out = []
    for g in parts:  # the overshoot moves nothing, but put the corners back on the exact points
        ring = [min(known, key=lambda k: math.dist(k, q)) for q in g.exterior.coords[:-1]]
        out.append(Polygon([q for i, q in enumerate(ring) if q != ring[i - 1]]))
    return out


def divide(poly: Polygon, glass=(), openings=(), solid=(), targets=(), made=(), limit=CONVEXITY) -> list[Polygon]:
    """Cut `poly` until every part is nearly convex. glass: [(wall point, outward normal, area)]."""
    parts, area, cut_length = [poly], poly.area, 0.0
    total_glass = sum(w for _, _, w in glass)
    while len(parts) < MAX_PARTS:
        todo = [p for p in parts if convexity(p) < limit]
        if not todo:
            break
        now = _cost(parts, glass, total_glass, area, cut_length)
        best = None
        for part in todo:
            rest = [p for p in parts if p is not part]
            for line, crossed in _cuts(part, targets, made, openings, solid):
                new = _divide(part, line)
                if len(new) != 2 or min(p.area for p in new) < MIN_PART:
                    continue
                cost = _cost(rest + new, glass, total_glass, area, cut_length + line.length) + 0.02 * crossed
                if best is None or cost < best[0] - 1e-9:
                    best = (cost, rest + new, line.length)
        if best is None or best[0] > now - 0.01:
            break
        parts = best[1]
        cut_length += best[2]
    return parts


def _span(p, u, width) -> LineString:
    return LineString([(p[0] + s * u[0] * width / 2, p[1] + s * u[1] * width / 2) for s in (-1, 1)])


def _by_lines(poly: Polygon, lines) -> list[Polygon]:
    parts = [poly]
    for a, c in lines:
        n = math.dist(a, c)
        ux, uy = (c[0] - a[0]) / n * 0.02, (c[1] - a[1]) / n * 0.02  # reach past the walls a little
        long = LineString([(a[0] - ux, a[1] - uy), (c[0] + ux, c[1] + uy)])
        parts = [Polygon(g.exterior.coords) for p in parts for g in split(p, long).geoms if g.area > 1e-3]
    return parts


def split_rooms(rooms, openings, settings, k, warns):
    """Replace non-convex rooms by their parts and hand the openings to the part they belong to.

    `settings`: building.json `split_zones` (False switches it off); a room's own `split` (False, True or a list of
    cut lines) goes first. Returns the new list of rooms.
    """
    conf = settings if isinstance(settings, dict) else {}
    limit = float(conf.get("convexity", CONVEXITY))
    min_room = float(conf["min_area"]) * k * k if conf.get("min_area") is not None else MIN_ROOM
    out = []
    for r in rooms:
        poly = Polygon(r.polygon)
        want = r.raw.get("split", settings is not False)
        mine = [o for o in openings if o.room == r.id]
        mids = {}
        for o in mine:  # `edge` counts the corners as written, which the parts do not have
            if o.edge is not None and o.at is None and want and 0 <= o.edge < len(r.raw_polygon):
                p, q = r.raw_polygon[o.edge], r.raw_polygon[(o.edge + 1) % len(r.raw_polygon)]
                mids[o.id] = ((p[0] + q[0]) / 2, (p[1] + q[1]) / 2)
        where = {o.id: o.at or mids.get(o.id) for o in mine}
        parts = [poly]
        if isinstance(want, list):
            parts = _by_lines(poly, [[(float(x) * k, float(y) * k) for x, y in line] for line in want])
            if len(parts) < 2:
                warns.append(f"room {r.id}: the 'split' lines do not cut the room; they must run from wall to wall")
        elif want and poly.is_valid and convexity(poly) < limit and \
                (poly.area >= min_room or r.raw.get("split") is True):
            glass, walls, solid = [], [], []
            for o in mine:
                if where[o.id] is None:
                    continue
                if o.kind == "skylight":
                    solid.append(Point(where[o.id]).buffer(math.hypot(o.width, o.height) / 2))
                    continue
                p, u, n = _on_wall(r.polygon, where[o.id])
                walls.append((_span(p, u, o.width), o.kind != "door"))
                if o.kind != "door":
                    glass.append((p, n, o.width * o.height))
            targets = [q for o in rooms if o is not r for q in o.polygon]
            made = [q for o in out if o.split_of for q in o.polygon]  # nearly equal cuts of two floors must be equal
            parts = divide(poly, glass, walls, solid, targets, made, limit)
        if len(parts) < 2:
            out.append(r)
            continue
        parts.sort(key=lambda p: -p.area)
        new = []
        for i, p in enumerate(parts, 1):
            ring = list(p.exterior.coords)[:-1]
            if not p.exterior.is_ccw:
                ring.reverse()
            new.append(replace(r, id=f"{r.id}_{i}", name=f"{r.name}, part {i}", polygon=ring, split_of=r.id))
        for o in mine:
            at = where[o.id]
            if at is None:
                continue
            if o.at is None:
                o.at, o.edge = at, None
            if o.kind == "skylight":
                o.room = min(new, key=lambda q: Polygon(q.polygon).distance(Point(at))).id  # noqa: B023
                continue
            p, u, _ = _on_wall(r.polygon, at)
            span = _span(p, u, o.width)
            pieces = []
            for q in new:
                on = span.intersection(Polygon(q.polygon).exterior.buffer(1e-4, cap_style="flat"))
                if on.length > 0.05:
                    s = sorted(span.project(Point(c)) for g in getattr(on, "geoms", [on]) for c in g.coords)
                    pieces.append((s[0], s[-1], q))
            if not pieces:
                o.room = min(new, key=lambda q: Polygon(q.polygon).distance(Point(p))).id  # noqa: B023
            elif len(pieces) == 1 or o.kind == "door":
                o.room = max(pieces, key=lambda w: w[1] - w[0])[2].id
            else:  # the cut ends on this window: one window per zone, each a frame width off the cut
                pieces.sort(key=lambda w: w[0])
                openings.remove(o)
                for n, (a, c, q) in enumerate(pieces, 1):
                    a, c = a + (FRAME if n > 1 else 0), c - (FRAME if n < len(pieces) else 0)
                    m = span.interpolate((a + c) / 2)
                    openings.append(replace(o, id=f"{o.id}_{n}", room=q.id, width=c - a, at=(m.x, m.y)))
                warns.append(f"opening {o.id} is split where room {r.id} was cut into zones")
        shape = ", ".join(f"{convexity(p):.2f}" for p in parts)
        warns.append(f"room {r.id} is not convex ({convexity(poly):.2f} of its hull) and became {len(new)} zones "
                     f"({new[0].id} ... {new[-1].id}; {shape}); set \"split\": false on the room to keep one zone, or give "
                     "the cut lines")
        out += new
    return out
