"""Openings sit on their wall's plane, and never overlap."""

import copy
import math

import pytest
from conftest import box_building

from pdfgeom import epjson, geometry, model


def raw_with(openings, **over):
    raw = box_building(openings=openings, **over)
    raw["levels"][0]["elevation"] = 0
    raw["rooms"][0]["ceiling"] = "flat_roof"
    raw.pop("attic")
    return raw


def op(i, x, w, h, sill, kind="window", **kw):
    return {"id": i, "room": "a", "kind": kind, "at": [x, 0], "width": w, "height": h, "sill": sill, **kw}


def run(raw):
    b = model.load(raw)
    geo = geometry.build(b)
    return geo, epjson.build(b, geo)[0]


@pytest.mark.parametrize("angle", [13.0, -23.88, 61.7])
def test_openings_of_skewed_walls_are_on_plane(angle):
    raw = raw_with([{"id": f"W{i}", "room": "a", "at": [x, 0, "C"], "width": 1.337, "height": 1, "sill": 0}
                    for i, x in enumerate((1.713, 4.291, 7.777))],
                   frames={"C": {"origin": [12.3456, 7.8912], "angle_deg": angle}})
    raw["rooms"][0]["polygon"] = [[0, 0, "C"], [10, 0, "C"], [10, 8, "C"], [0, 8, "C"]]
    _, ep = run(raw)
    assert epjson.audit(ep) == []
    wall = ep["BuildingSurface:Detailed"]["a_wall1"]["vertices"]
    (x1, y1), (x2, y2) = ((wall[i]["vertex_x_coordinate"], wall[i]["vertex_y_coordinate"]) for i in (1, 2))
    for f in ep["FenestrationSurface:Detailed"].values():
        for i in range(1, 5):
            x, y = f[f"vertex_{i}_x_coordinate"], f[f"vertex_{i}_y_coordinate"]
            off = abs((x2 - x1) * (y - y1) - (y2 - y1) * (x - x1)) / math.hypot(x2 - x1, y2 - y1)
            assert off < 2.54e-5  # SketchUp's coplanarity tolerance


def test_audit_finds_bad_geometry():
    _, ep = run(raw_with([op("W1", 2, 1, 1, 1), op("W2", 5, 1, 1, 1)]))
    assert epjson.audit(ep) == []
    bad = copy.deepcopy(ep)
    bad["FenestrationSurface:Detailed"]["W1"]["vertex_1_y_coordinate"] += 5e-5
    assert "off the plane" in epjson.audit(bad)[0]
    bad = copy.deepcopy(ep)
    for i in range(1, 5):
        bad["FenestrationSurface:Detailed"]["W2"][f"vertex_{i}_x_coordinate"] -= 2.5
    assert any("overlap" in e for e in epjson.audit(bad))
    bad = copy.deepcopy(ep)
    bad["BuildingSurface:Detailed"]["dup"] = copy.deepcopy(bad["BuildingSurface:Detailed"]["a_wall1"])
    assert any("in one plane" in e for e in epjson.audit(bad))
    bad = copy.deepcopy(ep)
    bad["FenestrationSurface:Detailed"]["W1"]["building_surface_name"] = "nope"
    assert "does not exist" in epjson.audit(bad)[0]
