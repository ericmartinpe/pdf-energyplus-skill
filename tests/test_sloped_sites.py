"""Sloping grade, building shading, skewed wings and oblique vector lines."""

import math

import pytest
from conftest import box_building
from shapely.geometry import Polygon

from pdfgeom import epjson, geometry, model, pdfkit, project


def run(raw):
    b = model.load(raw)
    geo = geometry.build(b)
    return b, geo, epjson.build(b, geo)[0]


def flat_box(**over):
    raw = box_building(**over)
    raw["levels"][0]["elevation"] = 0
    raw["rooms"][0]["ceiling"] = "flat_roof"
    raw.pop("attic")  # no attic and no cathedral ceiling: no pitch needed
    return raw


def area(s):
    return geometry.polygon_area_3d(s.vertices)


def test_sloping_grade_splits_a_wall_and_keeps_its_area():
    raw = flat_box(grade=[{"line": [[0, 0], [10, 0]], "z": [0, 2.5]}])
    _, geo, ep = run(raw)
    south = [s for s in geo["surfaces"] if s.kind == "wall" and all(abs(v[1]) < 1e-6 for v in s.vertices)]
    assert {s.boundary for s in south} == {"outside", "ground"}
    assert area(next(s for s in south if s.boundary == "ground")) == pytest.approx(12.5)
    assert sum(map(area, south)) == pytest.approx(25.0)
    assert all(abs(geometry.newell_normal(s.vertices)[1] + 1) < 1e-6 for s in south)  # all still face out
    assert ep["BuildingSurface:Detailed"]["a_wall1"]["outside_boundary_condition"] in ("Outdoors", "Ground")


def test_grade_step_and_fully_buried_wall():
    raw = flat_box(grade=[{"line": [[0, 0], [4, 0], [4, 0], [10, 0]], "z": [0, 0, 1, 1]},
                          {"line": [[10, 0], [10, 8]], "z": [3, 3]}])
    _, geo, _ = run(raw)
    ground = [s for s in geo["surfaces"] if s.boundary == "ground" and s.kind == "wall"]
    assert sorted(round(area(s), 3) for s in ground) == [6.0, 20.0]


def test_opening_sill_is_from_the_floor_and_lifts_out_of_the_ground():
    raw = flat_box(grade=[{"line": [[0, 0], [10, 0]], "z": [0.5, 0.5]}],
                   openings=[{"id": "W1", "room": "a", "at": [3, 0], "width": 1, "height": 1, "sill": 1},
                             {"id": "W2", "room": "a", "at": [7, 0], "width": 1, "height": 1.5, "sill": 0}])
    _, geo, _ = run(raw)
    z = {s.id: (min(v[2] for v in s.vertices), max(v[2] for v in s.vertices)) for s in geo["surfaces"]}
    assert z["W1"] == pytest.approx((1, 2)) and z["W2"] == pytest.approx((0.5, 1.5))
    assert any("W2" in w and "ground" in w for w in geo["warnings"])


def test_shading_overhang_is_convex_and_excludes_the_building():
    ring = [[-2, -2], [12, -2], [12, 10], [-2, 10]]
    raw = flat_box(shading=[{"id": "Eave", "polygon": ring, "z": 2.5, "subtract_levels": ["L1"]},
                            {"id": "Trellis", "polygon": [[12, 0], [15, 0], [15, 3], [12, 3]], "z": 2.5,
                             "transmittance": 0.4}])
    _, geo, ep = run(raw)
    eave = [s for s in geo["surfaces"] if s.id.startswith("Eave")]
    assert sum(map(area, eave)) == pytest.approx(14 * 12 - 80, rel=0.01)
    assert all(Polygon([v[:2] for v in s.vertices]).convex_hull.area == pytest.approx(area(s), rel=1e-3) for s in eave)
    rec = ep["Shading:Building:Detailed"]["Trellis"]
    assert ep["Schedule:Constant"][rec["transmittance_schedule_name"]]["hourly_value"] == 0.4


def test_frames_rotate_points():
    raw = flat_box(frames={"C": {"origin": [100, 50], "angle_deg": 30}})
    raw["rooms"][0]["polygon"] = [[0, 0, "C"], [10, 0, "C"], [10, 8, "C"], [0, 8, "C"]]
    b, geo, _ = run(raw)
    assert Polygon(b.rooms[0].polygon).area == pytest.approx(80, rel=1e-3)
    assert b.rooms[0].polygon[1] == pytest.approx((100 + 10 * math.cos(math.radians(30)), 55), abs=1e-3)
    raw["rooms"][0]["polygon"][0] = [0, 0, "X"]
    with pytest.raises(model.ModelError):
        model.load(raw)


def test_construction_tag_and_pairs_share_vertices():
    raw = flat_box(openings=[{"id": "W1", "room": "a", "at": [5, 0], "width": 1, "height": 1, "construction": "GL2"}])
    raw["levels"].append({"id": "L2", "elevation": 2.5, "ceiling_height": 2.5})
    raw["rooms"] += [{"id": "b", "level": "L2", "type": "room", "ceiling": "flat_roof",
                      "polygon": [[0, 0], [5, 0], [5, 8], [0, 8]]},
                     {"id": "c", "level": "L2", "type": "room", "ceiling": "flat_roof",
                      "polygon": [[5, 0], [10, 0], [10, 8], [5, 8], [5, 3]]}]
    _, _, ep = run(raw)
    assert ep["FenestrationSurface:Detailed"]["W1"]["construction_name"] == "PH window GL2"
    s = ep["BuildingSurface:Detailed"]
    for v in s.values():
        if v["outside_boundary_condition"] == "Surface":
            assert v["vertices"] == s[v["outside_boundary_condition_object"]]["vertices"][::-1]


def test_vectors_keep_the_direction_of_oblique_lines(tmp_path):
    pdf = tmp_path / "skew.pdf"
    stream = b"3 w 100 100 m 300 200 l S 100 300 m 300 200 l S"  # one rises to the right, one falls
    objs = [b"<</Type/Catalog/Pages 2 0 R>>", b"<</Type/Pages/Kids[3 0 R]/Count 1>>",
            b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 400 400]/Contents 4 0 R/Resources<<>>>>",
            b"<</Length %d>>stream\n%s\nendstream" % (len(stream), stream)]
    out, offs = b"%PDF-1.4\n", []
    for i, o in enumerate(objs, 1):
        offs.append(len(out))
        out += b"%d 0 obj%s endobj\n" % (i, o)
    x = len(out)
    out += b"xref\n0 5\n0000000000 65535 f \n" + b"".join(b"%010d 00000 n \n" % o for o in offs)
    pdf.write_bytes(out + b"trailer<</Size 5/Root 1 0 R>>\nstartxref\n%d\n%%%%EOF" % x)
    v = pdfkit.vectors(str(pdf), 1)
    assert sorted(ln["angle"] for ln in v["lines"]) == pytest.approx([26.57, 153.43], abs=0.05)
    assert {round(d["angle_deg"]) for d in v["wall_directions"]} == {27, 153}


@pytest.mark.engines
@pytest.mark.skipif(project.energyplus_cmd() is None, reason="EnergyPlus not found")
def test_energyplus_accepts_grade_and_shading(tmp_path):
    import json

    raw = flat_box(grade=[{"line": [[0, 0], [10, 0], [10, 8]], "z": [0, 2.5, 2.5]}],
                   shading=[{"id": "Eave", "polygon": [[-2, -2], [12, -2], [12, 10], [-2, 10]], "z": 2.5,
                             "subtract_levels": ["L1"], "transmittance": 0.2}])
    (tmp_path / "building.json").write_text(json.dumps(raw), encoding="utf-8")
    v = project.validate(project.Path(project.export(tmp_path, force=True)["epjson"]))
    assert v["ok"] and not v["warnings"], (v["severe"], v["warnings"])
