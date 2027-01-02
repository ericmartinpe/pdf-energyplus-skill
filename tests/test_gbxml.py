"""gbXML export: structure, adjacency, orientation and closed shells."""

import json
import math
import subprocess
import sys
import xml.etree.ElementTree as ET

import pytest
from conftest import SKILL, box_building, load_json

from pdfgeom import epjson, gbxml, geometry, model, project

EXAMPLE = SKILL / "examples" / "two-room" / "building.json"
FIXTURES = SKILL.parents[1] / "tests" / "fixtures"
MODELS = [EXAMPLE, FIXTURES / "qc_two_storey" / "building.json", FIXTURES / "laval" / "building_truth.json"]
N = "{" + gbxml.NS + "}"


def convert(ep):
    root, rep = gbxml.build(ep)
    return ET.fromstring(ET.tostring(root)), rep


def epj(raw):
    b = model.load(raw)
    return epjson.build(b, geometry.build(b))[0]


def loop(el):
    return [tuple(float(c.text) for c in p) for p in el.find(f"{N}PlanarGeometry/{N}PolyLoop")]


def normal(v):
    n = geometry.newell_normal(v)
    ln = math.sqrt(sum(c * c for c in n))
    return tuple(c / ln for c in n)


def volumes(root):
    return {s.findtext(N + "Name"): float(s.findtext(N + "Volume")) for s in root.iter(N + "Space")}


@pytest.mark.parametrize("path", MODELS)
def test_every_surface_and_opening_is_written_once(path):
    ep = epj(load_json(path))
    root, rep = convert(ep)
    surfs, fens = ep["BuildingSurface:Detailed"], ep["FenestrationSurface:Detailed"]
    paired = [s for s in surfs.values() if s["outside_boundary_condition"] == "Surface"]
    mirrored = [f for f in fens.values() if "outside_boundary_condition_object" in f]
    written = [s for s in root.iter(N + "Surface") if s.get("surfaceType") != "Shade"]
    assert len(written) == len(surfs) - len(paired) // 2
    assert len(list(root.iter(N + "Opening"))) == len(fens) - len(mirrored) // 2
    assert sum(len(s.findall(N + "AdjacentSpaceId")) == 2 for s in written) == len(paired) // 2 == rep["counts"]["interzone"]
    # ids are unique and every reference resolves
    ids = [e.get("id") for e in root.iter() if e.get("id")]
    assert len(ids) == len(set(ids))
    assert {v for e in root.iter() for k, v in e.attrib.items() if k.endswith("IdRef")} <= set(ids)


@pytest.mark.parametrize("path", MODELS)
def test_surface_normals_point_away_from_the_first_space(path):
    ep = epj(load_json(path))
    for s in convert(ep)[0].iter(N + "Surface"):
        if s.get("surfaceType") == "Shade":
            continue
        src = ep["BuildingSurface:Detailed"][s.findtext(N + "Name")]
        assert s.find(N + "AdjacentSpaceId").get("spaceIdRef") == "space_" + src["zone_name"]
        assert loop(s) == [pytest.approx(tuple(p.values())) for p in src["vertices"]]
        for o in s.iter(N + "Opening"):
            assert sum(a * b for a, b in zip(normal(loop(s)), normal(loop(o)))) == pytest.approx(1, abs=1e-4)


def test_box_geometry():
    raw = box_building(openings=[{"id": "W1", "room": "a", "at": [5, 0], "width": 1.5, "height": 1.2}])
    raw["project"]["north_arrow_deg"] = 30
    ep = epj(raw)
    root, rep = convert(ep)
    assert volumes(root)["a"] == pytest.approx(10 * 8 * 2.5)
    assert float(root.findtext(f"{N}Campus/{N}Building/{N}Space/{N}Area")) == pytest.approx(80)
    assert len(list(root.iter(N + "ShellGeometry"))) == 2  # the room and its attic
    assert not rep["notes"]
    north = ep["Building"]["box"]["north_axis"] % 360
    assert north and float(next(root.iter(N + "CADModelAzimuth")).text) == pytest.approx(north)
    (o,) = root.iter(N + "Opening")
    host = next(s for s in root.iter(N + "Surface") if o in list(s))
    rect = host.find(N + "RectangularGeometry")
    size = [float(rect.findtext(N + t)) for t in ("Azimuth", "Tilt", "Width", "Height")]
    assert size == pytest.approx([180, 90, 10, 2.5])  # relative to CADModelAzimuth
    at = [float(c.text) for c in o.find(f"{N}RectangularGeometry/{N}CartesianPoint")]
    assert at[0] == pytest.approx(5 - 1.5 / 2) and at[2] == 0


def test_vertex_rules_and_zone_origins():
    ep = epj(load_json(EXAMPLE))
    want = volumes(convert(ep)[0])
    # the same model written clockwise, with each zone drawn from its own turned origin
    a = math.radians(30)
    ep["GlobalGeometryRules"]["GlobalGeometryRules 1"]["vertex_entry_direction"] = "Clockwise"
    for z in ep["Zone"].values():
        z.update(x_origin=3.0, y_origin=-2.0, z_origin=1.0, direction_of_relative_north=30.0)

    def local(x, y, h):
        x, y = x - 3, y + 2
        return x * math.cos(a) - y * math.sin(a), x * math.sin(a) + y * math.cos(a), h - 1

    before = {k: [tuple(p.values()) for p in s["vertices"]] for k, s in ep["BuildingSurface:Detailed"].items()}
    for k, s in ep["BuildingSurface:Detailed"].items():
        s["vertices"] = [dict(zip(s["vertices"][0], local(*p))) for p in reversed(before[k])]
    ep.pop("FenestrationSurface:Detailed")
    root, _ = convert(ep)
    assert volumes(root) == pytest.approx(want, abs=1e-4)
    for s in root.iter(N + "Surface"):
        if s.get("surfaceType") != "Shade":
            assert loop(s) == [pytest.approx(p, abs=1e-5) for p in before[s.findtext(N + "Name")]]


def test_what_gbxml_cannot_hold_is_noted():
    ep = epj(box_building())
    name, wall = next((k, s) for k, s in ep["BuildingSurface:Detailed"].items() if s["surface_type"] == "Wall")
    wall["outside_boundary_condition"] = "Adiabatic"
    ep["Wall:Exterior"] = {"simple": {}}
    root, rep = convert(ep)
    el = next(s for s in root.iter(N + "Surface") if s.findtext(N + "Name") == name)
    assert el.get("surfaceType") == "InteriorWall" and len(el.findall(N + "AdjacentSpaceId")) == 1
    assert any("adiabatic" in n for n in rep["notes"]) and any("1 Wall:Exterior" in n for n in rep["notes"])
    ep["BuildingSurface:Detailed"].pop(name)
    assert any("not fully enclosed" in n for n in convert(ep)[1]["notes"])


def test_command_line(tmp_path):
    (tmp_path / "building.json").write_text(EXAMPLE.read_text(encoding="utf-8"), encoding="utf-8")
    cli = [sys.executable, str(SKILL / "scripts" / "pdf2epjson.py")]
    r = subprocess.run([*cli, "export", str(tmp_path), "--gbxml", "--force"], capture_output=True, text=True, encoding="utf-8")
    assert r.returncode == 0, r.stdout + r.stderr
    res = json.loads(r.stdout)
    xml = tmp_path / "out" / f"{tmp_path.name}.xml"
    assert res["gbxml"]["gbxml"] == str(xml) and xml.read_bytes().startswith(b"<?xml")
    other = tmp_path / "other.xml"
    assert project.to_gbxml(tmp_path / "out" / f"{tmp_path.name}.epJSON", other)["ok"]
    assert other.read_bytes() == xml.read_bytes()


def test_shading_and_open_boundaries():
    ep = epj(load_json(EXAMPLE))
    pair = [s for s in ep["BuildingSurface:Detailed"].values() if s["construction_name"] == "PH wall_interior"]
    for s in pair:
        s["construction_name"] = "PH open_boundary"
    corners = [(0, -1, 3), (4, -1, 3), (4, 0, 3), (0, 0, 3)]
    ep["Shading:Building:Detailed"] = {"canopy": {"vertices": [
        dict(zip(pair[0]["vertices"][0], p)) for p in corners]}}
    root, rep = convert(ep)
    kinds = [s.get("surfaceType") for s in root.iter(N + "Surface")]
    assert kinds.count("Air") == 1 and kinds.count("Shade") == 1 == rep["counts"]["shades"]
    shade = next(s for s in root.iter(N + "Surface") if s.get("surfaceType") == "Shade")
    assert loop(shade) == corners and shade.find(N + "AdjacentSpaceId") is None
