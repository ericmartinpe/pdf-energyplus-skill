"""Openings sit on their wall's plane, never overlap, and close glazing becomes one surface."""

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


STOREFRONT = [op("SF2_1", 2, 1, 2, 0), op("OH1", 3.6, 2, 2, 0, "glass_door"), op("SF2_transom", 3.05, 3.1, 0.3, 2)]


def test_storefront_becomes_one_window():
    geo, ep = run(raw_with(STOREFRONT))
    f = ep["FenestrationSurface:Detailed"]
    assert list(f) == ["SF2"] and f["SF2"]["surface_type"] == "Window"
    assert f["SF2"]["building_surface_name"] == "a_wall1"
    s = next(s for s in geo["surfaces"] if s.id == "SF2")
    assert s.area == pytest.approx(3.1 * 2.3, rel=1e-3)
    wall = next(s for s in geo["surfaces"] if s.id == "a_wall1")
    assert wall.children == ["SF2"] and wall.net_area == pytest.approx(wall.area - s.area)
    assert geo["merged_openings"][0]["merged"] == ["OH1", "SF2_1", "SF2_transom"]


@pytest.mark.parametrize("gap,n", [(0.30, 1), (0.31, 2)])
def test_one_foot_is_the_limit(gap, n):
    _, ep = run(raw_with([op("A1", 2, 1, 1, 1), op("B1", 3 + gap, 1, 1, 1)]))
    assert len(ep["FenestrationSurface:Detailed"]) == n


def test_opaque_door_is_never_merged_or_covered():
    geo, ep = run(raw_with([op("W1", 2, 1, 1.5, 0.5), op("D1", 2.6, 0.1, 2.1, 0, "door"), op("W2", 3.2, 1, 1.5, 0.5)]))
    assert set(ep["FenestrationSurface:Detailed"]) == {"W1", "D1", "W2"}
    assert any("stay separate" in w for w in geo["warnings"])
    with pytest.raises(model.ModelError, match="overlap"):
        run(raw_with([op("W1", 2, 1, 1.5, 0.5), op("D1", 2.2, 0.9, 2.1, 0, "door")]))


def test_merge_distance_can_be_changed_and_large_fill_is_reported():
    ops = [op("W1", 2, 1, 1, 1), op("W2", 3.1, 1, 1, 1)]
    assert len(run(raw_with(ops, merge_openings_within=0))[1]["FenestrationSurface:Detailed"]) == 2
    geo, ep = run(raw_with([op("W10", 2, 1, 2, 0), op("W11", 3.1, 1, 0.5, 1.5)]))
    assert list(ep["FenestrationSurface:Detailed"]) == ["W10"]  # "W1" would be a misleading shared name
    assert any("adds" in w and "glazed area" in w for w in geo["warnings"])


def test_mixed_glazing_types_keep_the_larger_and_report_areas():
    geo, ep = run(raw_with([op("W1", 3, 2, 1.5, 0), op("W1_top", 3, 2, 0.5, 1.5, construction="GL2")]))
    assert ep["FenestrationSurface:Detailed"]["W1"]["construction_name"] == "PH window"
    assert geo["merged_openings"][0]["area_by_construction_m2"] == {"(default)": 3.0, "GL2": 1.0}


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


def test_skylight_can_be_turned_with_a_skewed_wing():
    raw = raw_with([{"id": "SK", "room": "a", "kind": "skylight", "at": [3, 2], "width": 2, "height": 1,
                     "angle_deg": 90}])
    _, ep = run(raw)
    o = ep["FenestrationSurface:Detailed"]["SK"]
    xs, ys = ([o[f"vertex_{i}_{c}_coordinate"] for i in range(1, 5)] for c in "xy")
    assert (max(xs) - min(xs), max(ys) - min(ys)) == pytest.approx((1, 2))
    assert epjson.audit(ep) == []
