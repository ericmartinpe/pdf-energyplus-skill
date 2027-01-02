"""Convert the geometry of an epJSON model to gbXML. No EnergyPlus needed.

Made for geometry hand-off (e.g. DesignBuilder): one Space and one Zone per EnergyPlus zone, each with its closed
shell, one Surface per building surface with its Openings, and Shade surfaces. Constructions are names only; loads,
schedules and HVAC are not converted. Lengths are in metres.

- An interzone pair becomes ONE Surface with two AdjacentSpaceId, as gbXML requires. Its vertices are those of the
  side listed first, so the normal points away from the first space.
- gbXML has no adiabatic boundary: such a surface is written as an interior type with one AdjacentSpaceId, and noted.
- Building north_axis goes to CADModelAzimuth (the azimuth of the model's Y axis); the coordinates are not rotated.
- The file declares schema version 0.37 and uses only what later versions also accept, for older importers.
"""

from __future__ import annotations

import math
import re
import xml.etree.ElementTree as ET

from .model import ModelError

NS = "http://www.gbxml.org/schema"
DECIMALS = 6
SHADING = ("Shading:Building:Detailed", "Shading:Zone:Detailed", "Shading:Site:Detailed")
CONVERTED = ("BuildingSurface:Detailed", "FenestrationSurface:Detailed", *SHADING)
OPENING_TYPE = {"window": "FixedWindow", "door": "NonSlidingDoor", "glassdoor": "SlidingDoor"}
# geometry objects with another input form: reported, never dropped silently
OTHER_GEOMETRY = re.compile(r"^(Wall|Roof|RoofCeiling|Ceiling|Floor|Window|Door|GlazedDoor|FenestrationSurface|Shading"
                            r"|InternalMass)(:|$)")


def _dot(a, b) -> float:
    return sum(x * y for x, y in zip(a, b))


def _cross(a, b) -> tuple:
    return (a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0])


def _unit(a) -> tuple:
    n = math.sqrt(_dot(a, a))
    return tuple(x / n for x in a)


def _area_vector(v) -> tuple:
    """Outward normal with the polygon's area as its length."""
    o = v[0]
    d = [tuple(p[i] - o[i] for i in range(3)) for p in v]
    return tuple(sum(c) / 2 for c in zip(*(_cross(a, b) for a, b in zip(d, d[1:]))))


def _area(v) -> float:
    n = _area_vector(v)
    return math.sqrt(_dot(n, n))


def _num(x: float) -> str:
    return f"{round(x, DECIMALS) + 0.0:.{DECIMALS}f}"


class _Table(dict):
    """Objects of one class, looked up by name without case, as EnergyPlus does."""

    def __init__(self, objects: dict | None):
        super().__init__({k.casefold(): (k, v) for k, v in (objects or {}).items()})

    def find(self, name):
        return self.get(str(name or "").casefold(), (None, None))


class _Ids:
    """Unique xsd:ID values made from object names."""

    def __init__(self):
        self.used: set[str] = set()
        self.ids: dict[tuple, str] = {}

    def __call__(self, kind: str, name: str) -> str:
        key = (kind, name.casefold())
        if key not in self.ids:
            base = new = f"{kind}_" + re.sub(r"[^A-Za-z0-9_.-]", "_", name)
            n = 1
            while new in self.used:
                n += 1
                new = f"{base}_{n}"
            self.used.add(new)
            self.ids[key] = new
        return self.ids[key]


def _reader(ep: dict, zones: _Table):
    """Function (object, zone name) -> vertices in building coordinates, counterclockwise from outside."""
    rules = next(iter((ep.get("GlobalGeometryRules") or {}).values()), {})
    clockwise = str(rules.get("vertex_entry_direction", "")).casefold() == "clockwise"
    relative = str(rules.get("coordinate_system", "")).casefold() == "relative"

    def read(obj: dict, zone: str | None) -> list[tuple]:
        if "vertices" in obj:
            v = [tuple(float(p.get(f"vertex_{c}_coordinate", 0.0)) for c in "xyz") for p in obj["vertices"]]
        else:
            n = 4 if "vertex_4_x_coordinate" in obj else 3
            v = [tuple(float(obj.get(f"vertex_{i}_{c}_coordinate", 0.0)) for c in "xyz") for i in range(1, n + 1)]
        if clockwise:
            v.reverse()
        z = zones.find(zone)[1]
        if relative and z:
            a = math.radians(float(z.get("direction_of_relative_north") or 0.0))  # clockwise
            ox, oy, oz = (float(z.get(f"{c}_origin") or 0.0) for c in "xyz")
            v = [(ox + x * math.cos(a) + y * math.sin(a), oy - x * math.sin(a) + y * math.cos(a), oz + h)
                 for x, y, h in v]
        return v

    return read, relative


def _polyloop(parent, v) -> None:
    loop = ET.SubElement(parent, "PolyLoop")
    for p in v:
        cp = ET.SubElement(loop, "CartesianPoint")
        for c in p:
            ET.SubElement(cp, "Coordinate").text = _num(c)


def _geometry(el, v, host=None) -> None:
    """RectangularGeometry (position, and width x height with the true area) and PlanarGeometry.

    Seen from outside, the position is the lower left corner; for an opening it is measured from that of its host.
    """
    def frame(pts):
        n = _unit(_area_vector(pts))
        u = (1.0, 0.0, 0.0) if abs(n[2]) > 0.9999 else _unit((-n[1], n[0], 0.0))
        w = _cross(n, u)
        us, ws = [_dot(p, u) for p in pts], [_dot(p, w) for p in pts]
        return n, u, w, min(us), min(ws), max(us) - min(us), max(ws) - min(ws)

    n, u, w, u0, w0, width, height = frame(host or v)
    rect = ET.SubElement(el, "RectangularGeometry")
    if host is None:
        d = _dot(v[0], n)
        corner = tuple(u0 * u[i] + w0 * w[i] + d * n[i] for i in range(3))
        azimuth = 0.0 if abs(n[2]) > 0.9999 else math.degrees(math.atan2(n[0], n[1])) % 360
        ET.SubElement(rect, "Azimuth").text = _num(azimuth)
    else:
        us, ws = [_dot(p, u) for p in v], [_dot(p, w) for p in v]
        corner = (min(us) - u0, min(ws) - w0, 0.0)
        width, height = max(us) - min(us), max(ws) - min(ws)
    cp = ET.SubElement(rect, "CartesianPoint")
    for c in corner:
        ET.SubElement(cp, "Coordinate").text = _num(c)
    if host is None:
        ET.SubElement(rect, "Tilt").text = _num(math.degrees(math.acos(max(-1.0, min(1.0, n[2])))))
    k = math.sqrt(_area(v) / (width * height))
    ET.SubElement(rect, "Height").text = _num(height * k)
    ET.SubElement(rect, "Width").text = _num(width * k)
    _polyloop(ET.SubElement(el, "PlanarGeometry"), v)


def _surface_type(kind: str, boundary: str, v) -> str:
    if boundary == "outdoors":
        return {"wall": "ExteriorWall", "floor": "RaisedFloor"}.get(kind, "Roof")
    if boundary == "ground":
        if kind == "floor":
            return "SlabOnGrade" if min(p[2] for p in v) > -0.01 else "UndergroundSlab"
        return "UndergroundWall" if kind == "wall" else "UndergroundCeiling"
    return {"wall": "InteriorWall", "floor": "InteriorFloor"}.get(kind, "Ceiling")


def build(ep: dict) -> tuple[ET.Element, dict]:
    """gbXML root element, and a report with counts and notes."""
    zones, surfs = _Table(ep.get("Zone")), _Table(ep.get("BuildingSurface:Detailed"))
    fens = _Table(ep.get("FenestrationSurface:Detailed"))
    spaces = _Table(ep.get("Space"))
    if not zones or len(surfs) < 4:
        raise ModelError(["gbXML needs at least one Zone and four BuildingSurface:Detailed objects"])
    read, relative = _reader(ep, zones)
    ids, notes, errs = _Ids(), [], []
    skipped = {k: len(v) for k, v in ep.items() if OTHER_GEOMETRY.match(k) and k not in CONVERTED}
    if skipped:
        notes.append("geometry objects not converted: " + ", ".join(f"{n} {k}" for k, n in sorted(skipped.items())))

    verts, faces = {}, {k: [] for k in zones}
    for key, (name, s) in surfs.items():
        zone = str(s.get("zone_name", "")).casefold()
        if zone not in zones:
            errs.append(f"surface {name}: zone {s.get('zone_name')} does not exist")
            continue
        verts[key] = read(s, zone)
        if len(verts[key]) < 3 or _area(verts[key]) < 1e-6:
            errs.append(f"surface {name}: no area")
        faces[zone].append((s["surface_type"].casefold(), verts[key]))
    openings: dict[str, list] = {}
    for key, (name, f) in fens.items():
        host = str(f.get("building_surface_name", "")).casefold()
        if host not in surfs:
            errs.append(f"opening {name}: base surface {f.get('building_surface_name')} does not exist")
        else:
            openings.setdefault(host, []).append(key)
    if errs:
        raise ModelError(errs)

    bname, bld = next(iter((ep.get("Building") or {"Building": {}}).items()))
    root = ET.Element("gbXML", {"xmlns": NS, "temperatureUnit": "C", "lengthUnit": "Meters",
                                "areaUnit": "SquareMeters", "volumeUnit": "CubicMeters",
                                "useSIUnitsForResults": "true", "version": "0.37"})
    campus = ET.SubElement(root, "Campus", id="campus")
    loc = ET.SubElement(campus, "Location")
    site, where = next(iter((ep.get("Site:Location") or {}).items()), (None, {}))
    if site and site != "Site not set":  # the placeholder of epjson.build
        ET.SubElement(loc, "Name").text = site
        for tag, field in (("Longitude", "longitude"), ("Latitude", "latitude"), ("Elevation", "elevation")):
            ET.SubElement(loc, tag).text = str(where.get(field, 0.0))
    ET.SubElement(loc, "ZipcodeOrPostalCode").text = "00000"  # required by the schema; not known here
    north = float(bld.get("north_axis") or 0.0) % 360 if relative else 0.0  # EnergyPlus ignores it in World coordinates
    ET.SubElement(loc, "CADModelAzimuth").text = _num(north)

    building = ET.SubElement(campus, "Building", id="building", buildingType="Unknown")
    ET.SubElement(building, "Name").text = bname
    floor = {z: sum(_area(v) for k, v in fs if k == "floor") for z, fs in faces.items()}
    ET.SubElement(building, "Area").text = _num(sum(floor.values()))
    not_closed, empty = [], []
    for z, (name, rec) in zones.items():
        if not faces[z]:
            empty.append(name)
            continue
        if float(rec.get("multiplier") or 1) != 1:
            notes.append(f"zone {name}: multiplier {rec['multiplier']} is not converted")
        sp = ET.SubElement(building, "Space", id=ids("space", name), zoneIdRef=ids("zone", name))
        ET.SubElement(sp, "Name").text = name
        ET.SubElement(sp, "Area").text = _num(floor[z])
        ref = faces[z][0][1][0]
        shifted = [[tuple(p[i] - ref[i] for i in range(3)) for p in v] for _, v in faces[z]]
        volume = sum(_dot(v[0], _area_vector(v)) for v in shifted) / 3
        ET.SubElement(sp, "Volume").text = _num(abs(volume))
        gap = [sum(c) for c in zip(*map(_area_vector, shifted))]  # zero for a closed shell
        if math.sqrt(_dot(gap, gap)) > 0.01:
            not_closed.append(name)
        elif len(shifted) >= 4:
            shell = ET.SubElement(ET.SubElement(sp, "ShellGeometry", id=ids("shell", name), unit="Meters"), "ClosedShell")
            for _, v in faces[z]:
                _polyloop(shell, v)
    if not_closed:
        notes.append("zones not fully enclosed by their surfaces, written without a shell (volume is approximate): "
                     + ", ".join(not_closed))
    if empty:
        notes.append("zones without surfaces, omitted: " + ", ".join(empty))

    used: dict[str, str] = {}  # construction id -> name, in order of use

    def construction(obj: dict) -> str:
        name = obj.get("construction_name") or "Undefined"
        cid = ids("construction", name)
        used.setdefault(cid, name)
        return cid

    air = {k.casefold() for k in ep.get("Construction:AirBoundary") or {}} | {"ph open_boundary"}
    done: set[str] = set()
    counts = {"spaces": len(zones) - len(empty), "surfaces": 0, "interzone": 0, "openings": 0, "shades": 0}
    adiabatic, multiplied = 0, []
    for key, (name, s) in surfs.items():
        if key in done:
            continue
        done.add(key)
        zone = zones.find(s["zone_name"])[0]
        bc = str(s.get("outside_boundary_condition", "")).casefold()
        target = s.get("outside_boundary_condition_object")
        partner, other = None, None
        if bc == "surface":
            partner = str(target or "").casefold()
            if partner not in surfs:
                raise ModelError([f"surface {name}: its adjacent surface {target} does not exist"])
            if partner == key:  # facing itself is how older models write adiabatic
                partner, bc = None, "adiabatic"
            else:
                done.add(partner)
                other = zones.find(surfs[partner][1]["zone_name"])[0]
        elif bc in ("zone", "space"):
            other = zones.find(target if bc == "zone" else (spaces.find(target)[1] or {}).get("zone_name"))[0]
        elif bc.startswith("ground") or bc == "foundation":
            bc = "ground"
        elif bc not in ("outdoors", "adiabatic"):
            notes.append(f"surface {name}: boundary {s.get('outside_boundary_condition')} written as outdoors")
            bc = "outdoors"
        adiabatic += bc == "adiabatic"
        v = verts[key]
        stype = _surface_type(s["surface_type"].casefold(), bc, v)
        if other and str(s.get("construction_name", "")).casefold() in air:
            stype = "Air"
        el = ET.SubElement(campus, "Surface", id=ids("surface", name), surfaceType=stype,
                           constructionIdRef=construction(s), exposedToSun="true" if bc == "outdoors" else "false")
        ET.SubElement(el, "Name").text = name
        for z in (zone, other):
            if z:
                ET.SubElement(el, "AdjacentSpaceId", spaceIdRef=ids("space", z))
        _geometry(el, v)
        counts["surfaces"] += 1
        counts["interzone"] += bool(other)

        own = openings.get(key, [])
        mirrored = {str(fens[k][1].get("outside_boundary_condition_object", "")).casefold() for k in own}
        # an interzone opening exists on both sides: written once, like its surface
        extra = [k for k in openings.get(partner, []) if k not in mirrored] if partner else []
        for k in own + extra:
            fname, f = fens[k]
            fv = read(f, surfs[partner if k in extra else key][1]["zone_name"])
            if k in extra:
                fv.reverse()
            kind = str(f.get("surface_type", "")).casefold()
            if kind not in OPENING_TYPE:
                notes.append(f"opening {fname}: type {f.get('surface_type')} not converted")
                continue
            if float(f.get("multiplier") or 1) != 1:
                multiplied.append(fname)
            otype = OPENING_TYPE[kind]
            if kind == "window" and _unit(_area_vector(v))[2] > math.cos(math.radians(45)):
                otype = "FixedSkylight"
            o = ET.SubElement(el, "Opening", id=ids("opening", fname), openingType=otype, constructionIdRef=construction(f))
            ET.SubElement(o, "Name").text = fname
            _geometry(o, fv, host=v)
            counts["openings"] += 1
    if adiabatic:
        notes.append(f"{adiabatic} adiabatic surfaces written as interior surfaces with one adjacent space: gbXML has no "
                     "adiabatic boundary, so check them after the import")
    if multiplied:
        notes.append("openings drawn once although their multiplier is not 1: " + ", ".join(multiplied))

    for cls in SHADING:
        if cls == "Shading:Site:Detailed" and ep.get(cls) and north:
            notes.append(f"{len(ep[cls])} {cls} not converted: they do not turn with the building's north axis")
            continue
        for name, s in (ep.get(cls) or {}).items():
            base = surfs.find(s.get("base_surface_name"))[1] if cls == "Shading:Zone:Detailed" else None
            el = ET.SubElement(campus, "Surface", id=ids("shade", name), surfaceType="Shade",
                               constructionIdRef=construction({"construction_name": "Shading"}))
            ET.SubElement(el, "Name").text = name
            _geometry(el, read(s, (base or {}).get("zone_name")))
            counts["shades"] += 1

    for cid, name in used.items():
        ET.SubElement(ET.SubElement(root, "Construction", id=cid), "Name").text = name
    for z, (name, _) in zones.items():
        if faces[z]:
            ET.SubElement(ET.SubElement(root, "Zone", id=ids("zone", name)), "Name").text = name
    ET.indent(root)
    return root, {"counts": counts, "north_axis_deg": north, "notes": notes}
